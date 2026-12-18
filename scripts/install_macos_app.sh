#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_NAME="COMPUTER"
CONFIG_DIR="${HOME}/.config/computer"
CONFIG_FILE="${CONFIG_DIR}/config.yaml"
LOG_FILE="${HOME}/Library/Logs/${APP_NAME}.log"
VENV_BIN="${PROJECT_DIR}/.venv/bin/computer"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "ERROR: este instalador solo funciona en macOS."
  exit 1
fi

# Si /Applications no es escribible (usuario estándar), instala en ~/Applications.
APP_DIR="/Applications"
if [[ ! -d "${APP_DIR}" || ! -w "${APP_DIR}" ]]; then
  APP_DIR="${HOME}/Applications"
fi
APP_BUNDLE="${APP_DIR}/${APP_NAME}.app"

confirm() {
  local prompt="$1"
  local answer=""
  if [[ ! -t 0 ]]; then
    echo "ERROR: se necesita confirmación interactiva para: ${prompt}"
    return 1
  fi
  read -r -p "${prompt} [s/N] " answer || true
  local answer_lc
  answer_lc="$(printf '%s' "${answer}" | tr '[:upper:]' '[:lower:]')"
  case "${answer_lc}" in
    s|si|sí|y|yes) return 0 ;;
    *) return 1 ;;
  esac
}

find_brew() {
  if command -v brew >/dev/null 2>&1; then
    command -v brew
    return 0
  fi
  local candidate
  for candidate in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    if [[ -x "${candidate}" ]]; then
      echo "${candidate}"
      return 0
    fi
  done
  return 1
}

echo "== COMPUTER: preparando dependencias del sistema =="

# 1. Homebrew (necesario para uv y ffmpeg)
BREW="$(find_brew || true)"
if [[ -z "${BREW}" ]]; then
  echo "Falta Homebrew (gestor de paquetes de macOS)."
  if confirm "¿Instalar Homebrew ahora? (puede pedir tu contraseña de administrador)"; then
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    BREW="$(find_brew || true)"
  fi
  if [[ -z "${BREW}" ]]; then
    echo "ERROR: no se pudo instalar Homebrew. Instálalo manualmente y vuelve a ejecutar este script."
    exit 1
  fi
fi
eval "$("${BREW}" shellenv)"

# 2. uv (gestor de entorno Python)
if ! command -v uv >/dev/null 2>&1; then
  echo "Falta uv (gestor de dependencias Python)."
  if confirm "¿Instalar uv con Homebrew ahora?"; then
    "${BREW}" install uv
  else
    echo "ERROR: uv es necesario para instalar COMPUTER."
    exit 1
  fi
fi

# 3. ffmpeg (capturadora de pantalla para manos remotas)
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Falta ffmpeg (necesario para la capturadora de manos remotas)."
  if confirm "¿Instalar ffmpeg con Homebrew ahora?"; then
    "${BREW}" install ffmpeg
  else
    echo "ERROR: ffmpeg es necesario para manos remotas."
    exit 1
  fi
fi

# 4. Command Line Tools (clang, codesign y iconutil para compilar el launcher)
if ! xcode-select -p >/dev/null 2>&1 || ! /usr/bin/clang --version >/dev/null 2>&1; then
  echo "Faltan las Command Line Tools de Xcode (se usan para compilar el lanzador nativo)."
  if confirm "¿Instalar Command Line Tools ahora?"; then
    xcode-select --install >/dev/null 2>&1 || true
    echo "Completa la ventana de instalación de Command Line Tools..."
    while ! (xcode-select -p >/dev/null 2>&1 && /usr/bin/clang --version >/dev/null 2>&1); do
      if [[ ! -t 0 ]]; then
        echo "ERROR: Command Line Tools no está disponible."
        exit 1
      fi
      read -r -p "Cuando termine la instalación, pulsa Enter para continuar..." _ || true
    done
  else
    echo "ERROR: Command Line Tools es necesario para crear COMPUTER.app."
    exit 1
  fi
fi

echo "Instalando dependencias Python en .venv con uv..."
(cd "${PROJECT_DIR}" && uv sync --extra mlx --extra dev)
if [[ ! -x "${VENV_BIN}" ]]; then
  echo "ERROR: no se encontró ${VENV_BIN} tras uv sync."
  exit 1
fi

mkdir -p "${CONFIG_DIR}"
if [[ ! -f "${CONFIG_FILE}" && -f "${PROJECT_DIR}/config.yaml" ]]; then
  cp "${PROJECT_DIR}/config.yaml" "${CONFIG_FILE}"
  echo "Configuración inicial copiada a ${CONFIG_FILE}"
fi

echo "Generando ícono de aplicación (.icns)..."
ICONSET_DIR="$(mktemp -d)/AppIcon.iconset"
mkdir -p "${ICONSET_DIR}"

"${PROJECT_DIR}/.venv/bin/python" - "${ICONSET_DIR}" "${PROJECT_DIR}/src/computer/assets/enterprise_app.png" << 'PYEOF'
import sys
from pathlib import Path
from PIL import Image, ImageDraw

out_dir = Path(sys.argv[1])

def make_icon(size: int) -> Image.Image:
    # Fondo circular oscuro estilo LCARS + silueta dorada/blanca del USS Enterprise
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 512.0

    # Círculo exterior azul profundo con borde dorado LCARS
    pad = int(20 * s)
    d.ellipse((pad, pad, size - pad, size - pad), fill=(14, 22, 42, 255), outline=(245, 180, 65, 255), width=max(2, int(14 * s)))

    fg = (242, 246, 255, 255)
    accent = (14, 22, 42, 255)

    # Platillo principal (saucer)
    d.ellipse((int(146 * s), int(64 * s), int(366 * s), int(284 * s)), fill=fg)
    d.ellipse((int(218 * s), int(136 * s), int(294 * s), int(212 * s)), outline=accent, width=max(2, int(8 * s)))

    # Cuello dorsal y casco secundario
    d.rectangle((int(232 * s), int(268 * s), int(280 * s), int(336 * s)), fill=fg)
    d.rounded_rectangle((int(218 * s), int(316 * s), int(294 * s), int(438 * s)), radius=max(2, int(18 * s)), fill=fg)

    # Pilones de barquillas
    d.line([(int(230 * s), int(352 * s)), (int(128 * s), int(300 * s))], fill=fg, width=max(2, int(18 * s)))
    d.line([(int(282 * s), int(352 * s)), (int(384 * s), int(300 * s))], fill=fg, width=max(2, int(18 * s)))

    # Barquillas warp izquierda y derecha
    d.rounded_rectangle((int(92 * s), int(248 * s), int(144 * s), int(454 * s)), radius=max(2, int(16 * s)), fill=fg)
    d.rounded_rectangle((int(368 * s), int(248 * s), int(420 * s), int(454 * s)), radius=max(2, int(16 * s)), fill=fg)
    return img

for sz in (16, 32, 128, 256, 512):
    make_icon(sz).save(out_dir / f"icon_{sz}x{sz}.png")
    make_icon(sz * 2).save(out_dir / f"icon_{sz}x{sz}@2x.png")

# Guardar copia para que los diálogos de AppKit muestren el Enterprise y no el cohete de Python
app_icon_asset = Path(sys.argv[2])
app_icon_asset.parent.mkdir(parents=True, exist_ok=True)
make_icon(256).save(app_icon_asset)
PYEOF

echo "Creando bundle ${APP_BUNDLE}..."
rm -rf "${APP_BUNDLE}"
mkdir -p "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources"

iconutil -c icns "${ICONSET_DIR}" -o "${APP_BUNDLE}/Contents/Resources/AppIcon.icns"
rm -rf "$(dirname "${ICONSET_DIR}")"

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
    <string>0.2.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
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

# Compilar un ejecutable nativo Mach-O en C que embebe Python.framework directamente.
# Así NO se lanza Python.app como proceso hijo y macOS atribuye el 100% de los permisos
# (Accesibilidad, Grabación de pantalla, Micrófono, Red local) a COMPUTER.app.
PY_INC="$("${PROJECT_DIR}/.venv/bin/python" -c "import sysconfig; print(sysconfig.get_path('include'))")"
PY_PREFIX="$("${PROJECT_DIR}/.venv/bin/python" -c "import sysconfig; print(sysconfig.get_config_var('prefix'))")"
PY_DYLIB="${PY_PREFIX}/Python"

TMP_C="$(mktemp -t computer_launcher).c"
cat > "${TMP_C}" << CEOF
#include <Python.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    const char *log_path = "${LOG_FILE}";
    int fd = open(log_path, O_WRONLY | O_APPEND | O_CREAT, 0644);
    if (fd >= 0) {
        dup2(fd, STDOUT_FILENO);
        dup2(fd, STDERR_FILENO);
        close(fd);
    }

    setenv("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", 1);
    setenv("PYTHONUNBUFFERED", "1", 1);
    chdir("${PROJECT_DIR}");

    PyStatus status;
    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    config.parse_argv = 0;

    status = PyConfig_SetBytesString(&config, &config.program_name, "${PROJECT_DIR}/.venv/bin/python");
    if (PyStatus_Exception(status)) goto fail;

    char *py_argv[] = {
        "computer",
        "menubar",
        "--config",
        "${CONFIG_FILE}"
    };
    status = PyConfig_SetBytesArgv(&config, 4, py_argv);
    if (PyStatus_Exception(status)) goto fail;

    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) goto fail;

    int rc = PyRun_SimpleString(
        "import sys\\n"
        "from computer.cli import app\\n"
        "app(standalone_mode=False)\\n"
    );
    Py_Finalize();
    return rc == 0 ? 0 : 1;

fail:
    PyConfig_Clear(&config);
    Py_ExitStatusException(status);
    return 1;
}
CEOF

clang -O2 -I"${PY_INC}" "${TMP_C}" "${PY_DYLIB}" -Wl,-rpath,"${PY_PREFIX}" -o "${APP_BUNDLE}/Contents/MacOS/${APP_NAME}"
rm -f "${TMP_C}"

CODESIGN_IDENTITY="${CODESIGN_IDENTITY:-}"
if [[ -z "${CODESIGN_IDENTITY}" ]] && security find-identity -v -p codesigning 2>/dev/null | grep -q '"COMPUTER Local Signing"'; then
  CODESIGN_IDENTITY="COMPUTER Local Signing"
fi
if [[ -n "${CODESIGN_IDENTITY}" ]]; then
  codesign --force --deep --sign "${CODESIGN_IDENTITY}" "${APP_BUNDLE}"
else
  codesign --force --deep --sign - "${APP_BUNDLE}"
fi

if [[ "${1:-}" == "--autostart" ]]; then
  PLIST_DIR="${HOME}/Library/LaunchAgents"
  PLIST_PATH="${PLIST_DIR}/com.cibermx.computer.plist"
  mkdir -p "${PLIST_DIR}"
  cat > "${PLIST_PATH}" << LAEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.cibermx.computer</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/open</string>
        <string>-a</string>
        <string>${APP_BUNDLE}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
LAEOF
  echo "Inicio automático configurado en ${PLIST_PATH}"
fi

echo "Instalación completada: ${APP_BUNDLE}"
echo "Configuración persistente: ${CONFIG_FILE}"
echo "Logs: ${LOG_FILE}"
echo ""
echo "Permisos recomendados en Ajustes > Privacidad y seguridad:"
echo "  - Grabación de pantalla, Micrófono, Cámara (capturadora remota) y Accesibilidad para COMPUTER.app."
