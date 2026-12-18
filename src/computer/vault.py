"""Vault local cifrado de credenciales (AES-256-CBC + HMAC-SHA256 + PBKDF2)."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ENV_MASTER_KEY = "COMPUTER_VAULT_KEY"
MAGIC = b"CMPV1"
PBKDF2_ITERATIONS = 300_000


def _find_openssl() -> str:
    path = shutil.which("openssl")
    if not path:
        raise RuntimeError("No se encontró 'openssl' en PATH.")
    return path


def _derive_keys(master_password: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        master_password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=64,
    )
    return dk[:32], dk[32:]


def _aes_cbc(data: bytes, key: bytes, iv: bytes, decrypt: bool = False) -> bytes:
    openssl = _find_openssl()
    cmd = [openssl, "enc", "-aes-256-cbc"]
    if decrypt:
        cmd.append("-d")
    cmd.extend(["-K", key.hex(), "-iv", iv.hex()])
    proc = subprocess.run(cmd, input=data, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError("Error criptográfico al procesar el vault.")
    return proc.stdout


def encrypt_payload(payload: dict[str, Any], master_password: str) -> bytes:
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt = secrets.token_bytes(16)
    iv = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(master_password, salt)
    ciphertext = _aes_cbc(plaintext, enc_key, iv, decrypt=False)
    header_and_ct = MAGIC + salt + iv + ciphertext
    tag = hmac.new(mac_key, header_and_ct, hashlib.sha256).digest()
    return base64.b64encode(header_and_ct + tag) + b"\n"


def decrypt_payload(raw_file: bytes, master_password: str) -> dict[str, Any]:
    try:
        blob = base64.b64decode(raw_file.strip(), validate=True)
    except Exception as exc:
        raise ValueError("El archivo del vault está corrupto o no tiene formato válido.") from exc

    min_len = len(MAGIC) + 16 + 16 + 16 + 32
    if len(blob) < min_len or not blob.startswith(MAGIC):
        raise ValueError("Formato de vault desconocido o dañado.")

    salt = blob[5:21]
    iv = blob[21:37]
    ciphertext = blob[37:-32]
    tag = blob[-32:]

    enc_key, mac_key = _derive_keys(master_password, salt)
    expected_tag = hmac.new(mac_key, blob[:-32], hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Clave maestra incorrecta o archivo modificado.")

    plaintext = _aes_cbc(ciphertext, enc_key, iv, decrypt=True)
    return json.loads(plaintext.decode("utf-8"))


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def write_vault_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except Exception:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".vault_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


class Vault:
    """Vault cifrado con clave maestra en macOS Keychain (o variable de entorno)."""

    def __init__(
        self,
        path: str | Path = "~/.config/computer/vault.enc",
        *,
        keychain_service: str = "computer-vault",
        keychain_account: str = "master",
    ) -> None:
        self.path = Path(path).expanduser()
        self.keychain_service = keychain_service
        self.keychain_account = keychain_account

    def keychain_get(self) -> str | None:
        if sys.platform != "darwin":
            return None
        proc = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                self.keychain_service,
                "-a",
                self.keychain_account,
                "-w",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            secret = proc.stdout.strip()
            return secret or None
        return None

    def keychain_set(self, secret: str) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("El Keychain solo está disponible en macOS.")
        proc = subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-s",
                self.keychain_service,
                "-a",
                self.keychain_account,
                "-w",
                secret,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"No se pudo guardar la clave en Keychain: {proc.stderr.strip()}")

    def keychain_delete(self) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("El Keychain solo está disponible en macOS.")
        subprocess.run(
            [
                "security",
                "delete-generic-password",
                "-s",
                self.keychain_service,
                "-a",
                self.keychain_account,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def master_key(self, *, auto_create: bool = True) -> str:
        env_key = os.getenv(ENV_MASTER_KEY)
        if env_key:
            return env_key
        existing = self.keychain_get()
        if existing:
            return existing
        if not auto_create:
            raise RuntimeError(
                "No hay clave maestra del vault. Configúrala en Keychain o en "
                f"{ENV_MASTER_KEY}."
            )
        generated = secrets.token_urlsafe(32)
        self.keychain_set(generated)
        return generated

    def _load_payload(self, key: str, *, allow_missing: bool) -> dict[str, Any]:
        if not self.path.exists():
            if allow_missing:
                return {"version": 1, "created_at": now_iso(), "entries": {}}
            raise FileNotFoundError(f"No existe el vault en {self.path}")
        return decrypt_payload(self.path.read_bytes(), key)

    def _save_payload(self, payload: dict[str, Any], key: str) -> None:
        write_vault_atomic(self.path, encrypt_payload(payload, key))

    def list_entries(self) -> list[dict[str, str]]:
        key = self.master_key(auto_create=False)
        payload = self._load_payload(key, allow_missing=False)
        entries = payload.get("entries", {}) or {}
        result: list[dict[str, str]] = []
        for name, entry in sorted(entries.items(), key=lambda kv: kv[0].lower()):
            if not isinstance(entry, dict):
                continue
            result.append(
                {
                    "name": str(name),
                    "username": str(entry.get("username", "")),
                    "note": str(entry.get("note", "")),
                    "updated_at": str(entry.get("updated_at", "")),
                }
            )
        return result

    def get_entry(self, query: str, *, allow_missing_file: bool = False) -> tuple[str, dict[str, Any]] | None:
        cleaned = query.strip()
        if not cleaned:
            return None
        key = self.master_key(auto_create=False if not allow_missing_file else True)
        try:
            payload = self._load_payload(key, allow_missing=allow_missing_file)
        except FileNotFoundError:
            return None
        entries = payload.get("entries", {}) or {}
        if not entries:
            return None
        lowered = cleaned.lower()
        # 1. Coincidencia exacta por nombre
        for name, entry in entries.items():
            if name.lower() == lowered:
                return name, dict(entry)
        # 2. Coincidencia exacta por slug
        from computer.skills import slugify

        target_slug = slugify(cleaned)
        for name, entry in entries.items():
            if slugify(name) == target_slug:
                return name, dict(entry)
        # 3. Subcadena única
        matches = [
            (name, entry)
            for name, entry in entries.items()
            if lowered in name.lower() or name.lower() in lowered
        ]
        if len(matches) == 1:
            name, entry = matches[0]
            return name, dict(entry)
        # 4. Si solo existe una credencial, usarla directamente
        if len(entries) == 1:
            name, entry = next(iter(entries.items()))
            return name, dict(entry)
        return None

    def has_entry(self, query: str) -> bool:
        try:
            return self.get_entry(query) is not None
        except Exception:
            return False

    def set_entry(
        self,
        name: str,
        *,
        username: str = "",
        password: str = "",
        note: str = "",
    ) -> dict[str, str]:
        clean_name = " ".join(name.strip().split())
        if not clean_name:
            raise ValueError("El nombre de la entrada del vault es obligatorio.")
        key = self.master_key(auto_create=True)
        payload = self._load_payload(key, allow_missing=True)
        entries = payload.setdefault("entries", {})
        existing_key = None
        for candidate in entries:
            if candidate.lower() == clean_name.lower():
                existing_key = candidate
                break
        previous: dict[str, Any] = {}
        if existing_key is not None:
            previous = dict(entries.pop(existing_key) or {})
        final_username = username if username != "" else str(previous.get("username", ""))
        final_password = password if password != "" else str(previous.get("password", ""))
        final_note = note if note != "" else str(previous.get("note", ""))
        entries[clean_name] = {
            "username": final_username,
            "password": final_password,
            "note": final_note,
            "updated_at": now_iso(),
        }
        self._save_payload(payload, key)
        return {"name": clean_name, "username": final_username, "note": final_note}

    def delete_entry(self, query: str) -> bool:
        key = self.master_key(auto_create=False)
        payload = self._load_payload(key, allow_missing=False)
        entries = payload.get("entries", {}) or {}
        found = self.get_entry(query)
        if not found:
            return False
        real_name, _entry = found
        entries.pop(real_name, None)
        payload["entries"] = entries
        self._save_payload(payload, key)
        return True
