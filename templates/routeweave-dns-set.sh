#!/usr/bin/env bash
# Routeweave: атомарно обновить DNS-апстримы mihomo (DNS_PRIMARY/DNS_SECONDARY).
#
# Панель работает от непривилегированного routeweave и НЕ пишет .env или
# config.yaml напрямую: helper вызывается через sudo -n, строго проверяет
# IPv4, меняет только два ключа в /etc/routeweave/.env, перегенерирует
# config.yaml через root-owned копию render_mihomo.py и перезапускает
# mihomo. При ошибке перезапуска оба файла откатываются из резервных копий.
#
# Использование:
#   routeweave-dns-set.sh --primary <IPv4> [--secondary <IPv4|"">]
set -Eeuo pipefail

ETC="${ROUTEWEAVE_ETC:-/etc/routeweave}"
ENV_FILE="$ETC/.env"
CONFIG="$ETC/config.yaml"
DEFAULT_RENDER=/opt/routeweave-panel/render_mihomo.py
RENDER="${ROUTEWEAVE_RENDER:-$DEFAULT_RENDER}"
PYTHON="${ROUTEWEAVE_PYTHON:-/usr/bin/python3}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"

die() { echo "routeweave-dns-set: $*" >&2; exit 1; }

validate_ipv4() { # validate_ipv4 <имя ключа> <значение>
  local name="$1" value="${2-}"
  local -a octets=()
  local octet
  [ -n "$value" ] || die "$name: ожидается IPv4-адрес"
  [[ $value =~ ^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$ ]] \
    || die "$name: ожидается IPv4-адрес"
  IFS='.' read -r -a octets <<< "$value"
  [ "${#octets[@]}" -eq 4 ] || die "$name: ожидается IPv4-адрес"
  for octet in "${octets[@]}"; do
    [ "$((10#$octet))" -le 255 ] || die "$name: ожидается IPv4-адрес"
  done
}

PRIMARY_SET=0
SECONDARY_SET=0
PRIMARY=""
SECONDARY=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --primary)
      [ "$#" -ge 2 ] || die "для --primary нужно значение"
      [ "$PRIMARY_SET" -eq 0 ] || die "--primary указан дважды"
      PRIMARY="$2"; PRIMARY_SET=1; shift 2 ;;
    --secondary)
      [ "$#" -ge 2 ] || die "для --secondary нужно значение"
      [ "$SECONDARY_SET" -eq 0 ] || die "--secondary указан дважды"
      SECONDARY="$2"; SECONDARY_SET=1; shift 2 ;;
    *)
      die "неизвестный аргумент: $(printf '%q' "$1")" ;;
  esac
done

[ "$PRIMARY_SET" -eq 1 ] || die "нужен --primary <IPv4>"
validate_ipv4 "DNS_PRIMARY" "$PRIMARY"
if [ -n "$SECONDARY" ]; then
  validate_ipv4 "DNS_SECONDARY" "$SECONDARY"
fi

# Root-helper не должен исполнять renderer из пользовательского репозитория:
# в продакшене это root-owned копия из /opt/routeweave-panel.
if [ "$(id -u)" -eq 0 ] && [ "$RENDER" = "$DEFAULT_RENDER" ]; then
  if [ ! -f "$RENDER" ] || [ -L "$RENDER" ]; then
    die "render_mihomo.py не найден или является симлинком: $RENDER"
  fi
  [ "$(stat -c '%u' "$RENDER")" -eq 0 ] \
    || die "render_mihomo.py должен принадлежать root: $RENDER"
  RENDER_MODE=$(stat -c '%a' "$RENDER") || die "не удалось прочитать права $RENDER"
  [ "$(( 8#$RENDER_MODE & 8#022 ))" -eq 0 ] \
    || die "render_mihomo.py не должен быть доступен на запись группе/другим: $RENDER"
fi

[ ! -L "$ENV_FILE" ] || die "симлинк запрещён: $ENV_FILE"
[ ! -L "$CONFIG" ] || die "симлинк запрещён: $CONFIG"
[ -f "$ENV_FILE" ] || die "файл не найден: $ENV_FILE"
[ -f "$CONFIG" ] || die "файл не найден: $CONFIG"

ENV_MODE=$(stat -c '%a' "$ENV_FILE") || die "не удалось прочитать права $ENV_FILE"
ENV_OWNER=$(stat -c '%u:%g' "$ENV_FILE") || die "не удалось прочитать владельца $ENV_FILE"
CONFIG_MODE=$(stat -c '%a' "$CONFIG") || die "не удалось прочитать права $CONFIG"
CONFIG_OWNER=$(stat -c '%u:%g' "$CONFIG") || die "не удалось прочитать владельца $CONFIG"

NEW_ENV=""
NEW_CONFIG=""
BACKUP_ENV=""
BACKUP_CONFIG=""

cleanup() {
  [ -z "$NEW_ENV" ] || rm -f -- "$NEW_ENV" || true
  [ -z "$NEW_CONFIG" ] || rm -f -- "$NEW_CONFIG" || true
  [ -z "$BACKUP_ENV" ] || rm -f -- "$BACKUP_ENV" || true
  [ -z "$BACKUP_CONFIG" ] || rm -f -- "$BACKUP_CONFIG" || true
}
trap cleanup EXIT

NEW_ENV=$(mktemp "$ETC/.env.dns.XXXXXX") || die "не удалось создать временный файл в $ETC"
NEW_CONFIG=$(mktemp "$ETC/.config.dns.XXXXXX") || die "не удалось создать временный файл в $ETC"
BACKUP_ENV=$(mktemp "$ETC/.env.dns-bak.XXXXXX") || die "не удалось создать временный файл в $ETC"
BACKUP_CONFIG=$(mktemp "$ETC/.config.dns-bak.XXXXXX") || die "не удалось создать временный файл в $ETC"

preserve_file() { # preserve_file <файл> <mode> <owner>
  local path="$1" mode="$2" owner="$3"
  chmod "$mode" "$path" || die "не удалось выставить права $path"
  if [ "$(id -u)" -eq 0 ]; then
    chown "$owner" "$path" || die "не удалось выставить владельца $path"
  fi
}

cp -- "$ENV_FILE" "$BACKUP_ENV" || die "не удалось сделать резервную копию $ENV_FILE"
cp -- "$CONFIG" "$BACKUP_CONFIG" || die "не удалось сделать резервную копию $CONFIG"
preserve_file "$BACKUP_ENV" "$ENV_MODE" "$ENV_OWNER"
preserve_file "$BACKUP_CONFIG" "$CONFIG_MODE" "$CONFIG_OWNER"

if ! awk -v primary="$PRIMARY" -v secondary="$SECONDARY" '
  /^[[:space:]]*DNS_PRIMARY[[:space:]]*=/ {
    if (!done_primary) {
      print "DNS_PRIMARY=\047" primary "\047"
      done_primary = 1
    }
    next
  }
  /^[[:space:]]*DNS_SECONDARY[[:space:]]*=/ {
    if (!done_secondary) {
      print "DNS_SECONDARY=\047" secondary "\047"
      done_secondary = 1
    }
    next
  }
  { print }
  END {
    if (!done_primary) print "DNS_PRIMARY=\047" primary "\047"
    if (!done_secondary) print "DNS_SECONDARY=\047" secondary "\047"
  }
' "$ENV_FILE" > "$NEW_ENV"; then
  die "не удалось обновить $ENV_FILE"
fi
preserve_file "$NEW_ENV" "$ENV_MODE" "$ENV_OWNER"

if render_output=$("$PYTHON" "$RENDER" "$NEW_ENV" "$NEW_CONFIG" 2>&1 >/dev/null); then
  :
else
  render_rc=$?
  if [ -n "$render_output" ]; then
    while IFS= read -r line; do
      printf 'routeweave-dns-set: %s\n' "$line" >&2
    done <<< "$render_output"
  else
    printf 'routeweave-dns-set: render_mihomo.py завершился с кодом %s\n' "$render_rc" >&2
  fi
  exit 1
fi

[ -s "$NEW_CONFIG" ] || die "render_mihomo.py создал пустой $CONFIG"
NEW_CONFIG_MODE=$(stat -c '%a' "$NEW_CONFIG") || die "не удалось прочитать права $NEW_CONFIG"
[ "$NEW_CONFIG_MODE" = "600" ] \
  || die "неверные права нового $CONFIG: $NEW_CONFIG_MODE (ожидается 0600)"
if [ "$(id -u)" -eq 0 ]; then
  chown root:root "$NEW_CONFIG" || die "не удалось выставить владельца root:root на $NEW_CONFIG"
fi

# Сначала .env, затем config.yaml. Если второй mv упал — возвращаем .env.
if ! mv -f -- "$NEW_ENV" "$ENV_FILE"; then
  die "не удалось заменить $ENV_FILE"
fi
if ! mv -f -- "$NEW_CONFIG" "$CONFIG"; then
  if mv -f -- "$BACKUP_ENV" "$ENV_FILE"; then
    die "не удалось заменить $CONFIG — $ENV_FILE восстановлен из резервной копии"
  else
    die "не удалось заменить $CONFIG и не удалось восстановить $ENV_FILE из $BACKUP_ENV"
  fi
fi

if restart_output=$("$SYSTEMCTL" restart mihomo 2>&1); then
  cleanup
  trap - EXIT
  exit 0
else
  restart_rc=$?
fi
if [ -n "$restart_output" ]; then
  while IFS= read -r line; do
    printf 'routeweave-dns-set: systemctl restart mihomo: %s\n' "$line" >&2
  done <<< "$restart_output"
fi

rollback_failed=0
rollback_detail=""
if ! mv -f -- "$BACKUP_ENV" "$ENV_FILE"; then
  rollback_failed=1
  rollback_detail="$rollback_detail $ENV_FILE"
fi
if ! mv -f -- "$BACKUP_CONFIG" "$CONFIG"; then
  rollback_failed=1
  rollback_detail="$rollback_detail $CONFIG"
fi

if retry_output=$("$SYSTEMCTL" restart mihomo 2>&1); then
  retry_status="повторный restart выполнен"
else
  retry_status="повторный restart также не удался"
fi
if [ -n "$retry_output" ]; then
  while IFS= read -r line; do
    printf 'routeweave-dns-set: systemctl restart mihomo: %s\n' "$line" >&2
  done <<< "$retry_output"
fi

if [ "$rollback_failed" -ne 0 ]; then
  die "не удалось перезапустить mihomo (код $restart_rc) и не удалось откатить:$rollback_detail; $retry_status"
fi
die "не удалось перезапустить mihomo (код $restart_rc); файлы .env и config.yaml откачены из резервных копий; $retry_status"
