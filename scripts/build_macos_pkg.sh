#!/usr/bin/env bash
# Construye un paquete instalable de macOS (DMG + PKG) autocontenido para COMPUTER.
# Uso: ./scripts/build_macos_pkg.sh
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="COMPUTER"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "${PROJECT_DIR}/src/computer/__init__.py")"
VERSION="${VERSION:-0.2.1}"
ARCH="$(uname -m)"
PYTHON_VERSION="3.13.14"

BUILD_ROOT="${PROJECT_DIR}/build/macos-pkg"
DIST_DIR="${PROJECT_DIR}/dist"
APP_BUNDLE="${BUILD_ROOT}/${APP_NAME}.app"
PY_FRAMEWORK="${APP_BUNDLE}/Contents/Frameworks/libpython3.13.dylib"
PY_HOME="${APP_BUNDLE}/Contents/Resources/python"
FFMPEG_STAGE="${APP_BUNDLE}/Contents/Resources/bin"

DMG_PATH="${DIST_DIR}/${APP_NAME}-${VERSION}-macOS-${ARCH}.dmg"
PKG_PATH="${DIST_DIR}/${APP_NAME}-${VERSION}-macOS-${ARCH}.pkg"
SHA_PATH="${DIST_DIR}/${APP_NAME}-${VERSION}-macOS-${ARCH}.sha256"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "ERROR: este empaquetador solo funciona en macOS."
  exit 1
fi

for tool in uv clang iconutil codesign install_name_tool otool ditto hdiutil pkgbuild shasum; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "ERROR: falta la herramienta '${tool}'. Instala Xcode Command Line Tools y uv."
    exit 1
  fi
done

# Identidad de firma estable (si existe) para conservar permisos TCC entre actualizaciones.
# Puedes forzarla con: CODESIGN_IDENTITY="Mi Certificado" ./scripts/build_macos_pkg.sh
CODESIGN_IDENTITY="${CODESIGN_IDENTITY:-}"
if [[ -z "${CODESIGN_IDENTITY}" ]]; then
  if security find-identity -v -p codesigning 2>/dev/null | grep -q '"COMPUTER Local Signing"'; then
    CODESIGN_IDENTITY="COMPUTER Local Signing"
  fi
fi
if [[ -n "${CODESIGN_IDENTITY}" ]]; then
  echo "Firma estable: ${CODESIGN_IDENTITY}"
else
  echo "Firma ad-hoc (los permisos TCC podrían pedirse de nuevo tras actualizar)"
fi

echo "== COMPUTER ${VERSION} (${ARCH}) =="
echo "[1/8] Preparando Python ${PYTHON_VERSION} gestionado por uv..."
uv python install "${PYTHON_VERSION}" >/dev/null
PY_BIN="$(uv python find "${PYTHON_VERSION}" --python-preference only-managed)"
PY_ROOT="$(cd "$(dirname "$(dirname "${PY_BIN}")")" && pwd -P)"
if [[ ! -f "${PY_ROOT}/lib/libpython3.13.dylib" ]]; then
  echo "ERROR: no se encontró libpython3.13.dylib en ${PY_ROOT}"
  exit 1
fi

rm -rf "${BUILD_ROOT}"
mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Frameworks" "${APP_BUNDLE}/Contents/Resources" "${DIST_DIR}"

echo "[2/8] Copiando runtime Python autocontenido..."
ditto "${PY_ROOT}" "${PY_HOME}"
cp -L "${PY_HOME}/lib/libpython3.13.dylib" "${PY_FRAMEWORK}"
install_name_tool -id "@rpath/libpython3.13.dylib" "${PY_FRAMEWORK}"
# La copia de Resources conserva el install name original con la ruta del build;
# neutralizarlo evita filtrar el nombre de usuario del equipo que compila.
install_name_tool -id "@rpath/libpython3.13.dylib" "${PY_HOME}/lib/libpython3.13.dylib"
# Quitar contenido no necesario en ejecución para aligerar el paquete
rm -rf "${PY_HOME}/include" "${PY_HOME}/share" \
  "${PY_HOME}/lib/python3.13/test" \
  "${PY_HOME}/lib/python3.13/idlelib" \
  "${PY_HOME}/lib/python3.13/tkinter" \
  "${PY_HOME}/lib/python3.13/turtledemo" \
  "${PY_HOME}/bin/idle3"* "${PY_HOME}/bin/idle3.13"* 2>/dev/null || true

echo "[3/8] Instalando COMPUTER y dependencias Python dentro de la app..."
(
  cd "${PROJECT_DIR}"
  uv build --wheel --out-dir "${BUILD_ROOT}/wheels" . >/dev/null
)
WHEEL_PATH="$(ls "${BUILD_ROOT}"/wheels/computer-*.whl | head -n 1)"
if [[ -z "${WHEEL_PATH}" ]]; then
  echo "ERROR: no se generó el wheel de COMPUTER."
  exit 1
fi
uv pip install \
  --python "${PY_HOME}/bin/python3.13" \
  --target "${PY_HOME}/lib/python3.13/site-packages" \
  "${WHEEL_PATH}[mlx]" >/dev/null

echo "[4/8] Empaquetando ffmpeg y sus librerías (para la capturadora)..."
SYSTEM_FFMPEG="$(command -v ffmpeg || true)"
if [[ -z "${SYSTEM_FFMPEG}" ]]; then
  echo "ERROR: se necesita ffmpeg en el equipo de build (brew install ffmpeg)."
  exit 1
fi
mkdir -p "${FFMPEG_STAGE}"
cp -L "${SYSTEM_FFMPEG}" "${FFMPEG_STAGE}/ffmpeg"
chmod +x "${FFMPEG_STAGE}/ffmpeg"
python3 - "${SYSTEM_FFMPEG}" "${FFMPEG_STAGE}/ffmpeg" "${FFMPEG_STAGE}" <<'PYEOF'
import os
import shutil
import subprocess
import sys

system_ffmpeg, staged_ffmpeg, out_dir = sys.argv[1], sys.argv[2], sys.argv[3]
system_ffmpeg_real = os.path.realpath(system_ffmpeg)

def otool_deps(path: str) -> list[str]:
    out = subprocess.check_output(["otool", "-L", path], text=True, stderr=subprocess.DEVNULL)
    deps: list[str] = []
    for line in out.splitlines()[1:]:
        dep = line.strip().split(" (compatibility")[0].strip()
        if not dep:
            continue
        if dep == path or os.path.realpath(dep) == os.path.realpath(path):
            continue
        deps.append(dep)
    return deps

def is_third_party(dep: str) -> bool:
    return dep.startswith(("/opt/homebrew/", "/usr/local/"))

queue = [system_ffmpeg_real]
visited: dict[str, list[str]] = {}
copied: dict[str, str] = {}  # realpath -> basename

while queue:
    node = queue.pop(0)
    if node in visited:
        continue
    deps = otool_deps(node)
    visited[node] = deps
    for dep in deps:
        if not is_third_party(dep):
            continue
        real = os.path.realpath(dep)
        if not os.path.exists(real):
            continue
        base = os.path.basename(real)
        if base not in copied.values():
            copied[real] = base
            dst = os.path.join(out_dir, base)
            shutil.copy2(real, dst)
            subprocess.run(["chmod", "u+w", dst], check=True)
        if real not in visited:
            queue.append(real)

def patch_target(target: str, source_node: str, is_dylib: bool) -> None:
    subprocess.run(["chmod", "u+w", target], check=True)
    for dep in visited.get(source_node, []):
        if not is_third_party(dep):
            continue
        real = os.path.realpath(dep)
        base = copied.get(real)
        if not base:
            base = os.path.basename(real)
        subprocess.run(
            ["install_name_tool", "-change", dep, f"@loader_path/{base}", target],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    if is_dylib:
        subprocess.run(
            ["install_name_tool", "-id", f"@loader_path/{os.path.basename(target)}", target],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    subprocess.run(
        ["codesign", "--force", "--sign", "-", "--timestamp=none", target],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

patch_target(staged_ffmpeg, system_ffmpeg_real, is_dylib=False)
for real, base in copied.items():
    patch_target(os.path.join(out_dir, base), real, is_dylib=True)

# Verificar que no queden referencias a Homebrew en el binario ni en las librerías copiadas.
for target in [staged_ffmpeg, *[os.path.join(out_dir, b) for b in copied.values()]]:
    out = subprocess.check_output(["otool", "-L", target], text=True)
    leftovers = [
        line.strip().split(" (compatibility")[0].strip()
        for line in out.splitlines()[1:]
        if "/opt/homebrew/" in line or "/usr/local/" in line
    ]
    if leftovers:
        raise SystemExit(f"Dependencias externas sin empaquetar en {target}: {leftovers}")
print(f"  ffmpeg empaquetado con {len(copied)} librerías")
PYEOF
"${FFMPEG_STAGE}/ffmpeg" -version >/dev/null

echo "[5/8] Generando ícono y recursos de la app..."
ICONSET_DIR="${BUILD_ROOT}/AppIcon.iconset"
mkdir -p "${ICONSET_DIR}"
"${PY_HOME}/bin/python3.13" - "${ICONSET_DIR}" "${PROJECT_DIR}/src/computer/assets/enterprise_app.png" <<'PYEOF'
import sys
from pathlib import Path
from PIL import Image, ImageDraw

out_dir = Path(sys.argv[1])

def make_icon(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 512.0
    pad = int(20 * s)
    d.ellipse((pad, pad, size - pad, size - pad), fill=(14, 22, 42, 255), outline=(245, 180, 65, 255), width=max(2, int(14 * s)))
    fg = (242, 246, 255, 255)
    accent = (14, 22, 42, 255)
    d.ellipse((int(146 * s), int(64 * s), int(366 * s), int(284 * s)), fill=fg)
    d.ellipse((int(218 * s), int(136 * s), int(294 * s), int(212 * s)), outline=accent, width=max(2, int(8 * s)))
    d.rectangle((int(232 * s), int(268 * s), int(280 * s), int(336 * s)), fill=fg)
    d.rounded_rectangle((int(218 * s), int(316 * s), int(294 * s), int(438 * s)), radius=max(2, int(18 * s)), fill=fg)
    d.line([(int(230 * s), int(352 * s)), (int(128 * s), int(300 * s))], fill=fg, width=max(2, int(18 * s)))
    d.line([(int(282 * s), int(352 * s)), (int(384 * s), int(300 * s))], fill=fg, width=max(2, int(18 * s)))
    d.rounded_rectangle((int(92 * s), int(248 * s), int(144 * s), int(454 * s)), radius=max(2, int(16 * s)), fill=fg)
    d.rounded_rectangle((int(368 * s), int(248 * s), int(420 * s), int(454 * s)), radius=max(2, int(16 * s)), fill=fg)
    return img

for sz in (16, 32, 128, 256, 512):
    make_icon(sz).save(out_dir / f"icon_{sz}x{sz}.png")
    make_icon(sz * 2).save(out_dir / f"icon_{sz}x{sz}@2x.png")

app_icon_asset = Path(sys.argv[2])
app_icon_asset.parent.mkdir(parents=True, exist_ok=True)
make_icon(256).save(app_icon_asset)
PYEOF
iconutil -c icns "${ICONSET_DIR}" -o "${APP_BUNDLE}/Contents/Resources/AppIcon.icns"

echo "[6/8] Compilando launcher nativo (Python embebido)..."
cat > "${BUILD_ROOT}/launcher.c" << 'CEOF'
#include <Python.h>
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    char exe[PATH_MAX];
    uint32_t size = sizeof(exe);
    if (_NSGetExecutablePath(exe, &size) != 0) {
        return 1;
    }
    char resolved[PATH_MAX];
    if (!realpath(exe, resolved)) {
        return 1;
    }
    // resolved = <app>/Contents/MacOS/COMPUTER
    char *slash = strrchr(resolved, '/');
    if (slash) *slash = '\0';
    slash = strrchr(resolved, '/');
    if (slash) *slash = '\0';

    char py_home[PATH_MAX];
    snprintf(py_home, sizeof(py_home), "%s/Resources/python", resolved);
    char py_exe[PATH_MAX];
    snprintf(py_exe, sizeof(py_exe), "%s/bin/python3.13", py_home);
    char ffmpeg_bin[PATH_MAX];
    snprintf(ffmpeg_bin, sizeof(ffmpeg_bin), "%s/Resources/bin", resolved);

    const char *old_path = getenv("PATH");
    char new_path[8192];
    snprintf(
        new_path, sizeof(new_path),
        "%s:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin%s%s",
        ffmpeg_bin,
        (old_path && old_path[0]) ? ":" : "",
        (old_path && old_path[0]) ? old_path : ""
    );
    setenv("PATH", new_path, 1);
    setenv("PYTHONUNBUFFERED", "1", 1);
    setenv("PYTHONHOME", py_home, 1);

    const char *home = getenv("HOME");
    if (home && home[0]) {
        char log_dir[PATH_MAX];
        char log_path[PATH_MAX];
        snprintf(log_dir, sizeof(log_dir), "%s/Library/Logs", home);
        mkdir(log_dir, 0755);
        snprintf(log_path, sizeof(log_path), "%s/Library/Logs/COMPUTER.log", home);
        int fd = open(log_path, O_WRONLY | O_APPEND | O_CREAT, 0644);
        if (fd >= 0) {
            dup2(fd, STDOUT_FILENO);
            dup2(fd, STDERR_FILENO);
            close(fd);
        }
        chdir(home);
    }

    char *default_argv[] = {"computer", "menubar", NULL};
    char **py_argv = default_argv;
    int py_argc = 2;
    if (argc > 1) {
        py_argv = calloc((size_t)argc + 1, sizeof(char *));
        if (!py_argv) return 1;
        py_argv[0] = "computer";
        for (int i = 1; i < argc; i++) {
            py_argv[i] = argv[i];
        }
        py_argv[argc] = NULL;
        py_argc = argc;
    }

    PyStatus status;
    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    config.parse_argv = 0;
    config.write_bytecode = 0;

    status = PyConfig_SetBytesString(&config, &config.home, py_home);
    if (PyStatus_Exception(status)) { PyConfig_Clear(&config); return 2; }

    status = PyConfig_SetBytesString(&config, &config.program_name, py_exe);
    if (PyStatus_Exception(status)) { PyConfig_Clear(&config); return 3; }

    status = PyConfig_SetBytesArgv(&config, py_argc, py_argv);
    if (PyStatus_Exception(status)) { PyConfig_Clear(&config); return 4; }

    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) return 5;

    int rc = PyRun_SimpleString(
        "import sys\n"
        "from computer.cli import app\n"
        "try:\n"
        "    app(standalone_mode=False)\n"
        "except SystemExit as exc:\n"
        "    code = exc.code\n"
        "    if code is None:\n"
        "        code = 0\n"
        "    sys.exit(int(code) if isinstance(code, int) else 0)\n"
    );
    Py_Finalize();
    return rc == 0 ? 0 : 1;
}
CEOF

clang -O2 \
  -I"${PY_ROOT}/include/python3.13" \
  "${BUILD_ROOT}/launcher.c" \
  -L"${PY_HOME}/lib" -lpython3.13 \
  -Wl,-rpath,@executable_path/../Frameworks \
  -o "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"
OLD_LIBPY="$(otool -L "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}" | awk '/libpython3\.13\.dylib/ {print $1; exit}')"
if [[ -n "${OLD_LIBPY}" && "${OLD_LIBPY}" != "@rpath/libpython3.13.dylib" ]]; then
  install_name_tool -change "${OLD_LIBPY}" "@rpath/libpython3.13.dylib" "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"
fi

cat > "${APP_BUNDLE}/Contents/Info.plist" << PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>es</string>
    <key>CFBundleDisplayName</key>
    <string>COMPUTER</string>
    <key>CFBundleExecutable</key>
    <string>COMPUTER</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>com.cibermx.computer</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>COMPUTER</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>${VERSION}</string>
    <key>CFBundleVersion</key>
    <string>${VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSMicrophoneUsageDescription</key>
    <string>COMPUTER necesita acceso al micrófono para detectar la palabra clave y tus órdenes de voz localmente.</string>
    <key>NSScreenCaptureUsageDescription</key>
    <string>COMPUTER necesita acceso a la grabación de pantalla para que la IA de visión vea tu escritorio al ejecutar una orden.</string>
    <key>NSCameraUsageDescription</key>
    <string>COMPUTER necesita acceso a la capturadora de video para ver la pantalla del computador remoto en modo manos remotas.</string>
    <key>NSLocalNetworkUsageDescription</key>
    <string>COMPUTER necesita acceso a la red local para conectarse a tu servidor local de IA y al puente HID de manos remotas.</string>
</dict>
</plist>
PLISTEOF

# Asegurar que el wheel incluyó los assets y que las importaciones críticas funcionan.
"${PY_HOME}/bin/python3.13" - <<'PYEOF'
import importlib
for name in ("computer", "computer.cli", "computer.menubar", "PIL", "mss", "httpx", "openai", "sounddevice", "pynput", "AppKit"):
    importlib.import_module(name)
from pathlib import Path
import computer
assets = Path(computer.__file__).parent / "assets" / "enterprise.png"
assert assets.exists(), f"Falta asset empaquetado: {assets}"
print("  importaciones OK")
PYEOF

# Eliminar bytecode compilado: evita rutas absolutas del equipo de build dentro de la app.
find "${APP_BUNDLE}" -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
find "${APP_BUNDLE}" -type f -name "*.pyc" -delete 2>/dev/null || true

# Sanear rutas absolutas del equipo de build en archivos de texto (shebangs,
# metadatos del wheel y sysconfig). No toca binarios.
"${PY_HOME}/bin/python3.13" - "${APP_BUNDLE}" "${BUILD_ROOT}" "${PROJECT_DIR}" "${HOME}" <<'PYEOF'
import sys
from pathlib import Path

bundle, build_root, project_dir, home_dir = sys.argv[1:5]
replacements = sorted(
    [
        (build_root, "/Applications/COMPUTER.app"),
        (project_dir, "/opt/computer"),
        (home_dir, "/Users/computer"),
    ],
    key=lambda item: len(item[0]),
    reverse=True,
)
needles = [old.encode("utf-8") for old, _ in replacements if old]
for path in Path(bundle).rglob("*"):
    if not path.is_file() or path.is_symlink():
        continue
    try:
        data = path.read_bytes()
    except OSError:
        continue
    if b"\x00" in data or not any(needle in data for needle in needles):
        continue
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        continue
    for old, new in replacements:
        text = text.replace(old, new)
    encoded = text.encode("utf-8")
    if encoded != data:
        path.write_bytes(encoded)
print("  rutas saneadas")
PYEOF

# El script de saneado ejecuta Python desde el bundle y puede recrear bytecode:
# eliminarlo de nuevo para no dejar rutas absolutas compiladas.
find "${APP_BUNDLE}" -type d -name "__pycache__" -prune -exec rm -rf {} + 2>/dev/null || true
find "${APP_BUNDLE}" -type f -name "*.pyc" -delete 2>/dev/null || true

if [[ -n "${CODESIGN_IDENTITY}" ]]; then
  codesign --force --deep --sign "${CODESIGN_IDENTITY}" "${APP_BUNDLE}"
  codesign --verify --deep --strict "${APP_BUNDLE}"
else
  codesign --force --deep --sign - "${APP_BUNDLE}"
  codesign --verify --deep --strict "${APP_BUNDLE}"
fi

echo "[7/8] Creando DMG de instalación..."
DMG_DIR="${BUILD_ROOT}/dmg"
rm -rf "${DMG_DIR}"
mkdir -p "${DMG_DIR}"
ditto "${APP_BUNDLE}" "${DMG_DIR}/${APP_NAME}.app"
ln -s /Applications "${DMG_DIR}/Applications"
rm -f "${DMG_PATH}"
hdiutil create -volname "${APP_NAME}" -srcfolder "${DMG_DIR}" -ov -format UDZO "${DMG_PATH}" >/dev/null

echo "[8/8] Creando PKG de instalación..."
rm -f "${PKG_PATH}"
pkgbuild \
  --component "${APP_BUNDLE}" \
  --install-location "/Applications" \
  --identifier "com.cibermx.computer" \
  --version "${VERSION}" \
  "${PKG_PATH}" >/dev/null

(
  cd "${DIST_DIR}"
  shasum -a 256 "$(basename "${DMG_PATH}")" "$(basename "${PKG_PATH}")" > "$(basename "${SHA_PATH}")"
)

if [[ "${KEEP_BUILD:-0}" != "1" ]]; then
  rm -rf "${BUILD_ROOT}"
fi

echo ""
echo "Paquetes generados:"
ls -lh "${DMG_PATH}" "${PKG_PATH}" "${SHA_PATH}"
echo ""
echo "Instalación:"
echo "  - DMG: abre el .dmg y arrastra COMPUTER.app a Aplicaciones."
echo "  - PKG: doble clic y sigue el asistente (instala en /Applications)."
echo "  - La app es autocontenida: incluye Python, dependencias y ffmpeg."
