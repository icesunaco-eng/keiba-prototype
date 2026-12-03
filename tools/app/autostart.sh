#!/bin/sh
# Macにログインしたら確認アプリを自動で起動する（launchd）。127.0.0.1 だけ・通知あり。
#   sh tools/app/autostart.sh install    入れる（すぐ起動もする）
#   sh tools/app/autostart.sh install --lan  同じWi-FiのiPhoneからも開ける（.env の KEIBA_APP_PASSPHRASE が要る）
#   sh tools/app/autostart.sh install --tailscale 名前.ts.net  Tailscale でつないだ自分の端末からも開ける
#       （外から用の入口 127.0.0.1:8766。.env の KEIBA_APP_PASSPHRASE と、`tailscale serve --bg http://127.0.0.1:8766` が要る）
#   sh tools/app/autostart.sh uninstall  外す（plist はゴミ箱へ）
#   sh tools/app/autostart.sh status     動いているか
set -e
LABEL=com.heroines.keiba-app
REPO=$(cd "$(dirname "$0")/../.." && pwd)
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$REPO/data/app/app.log"
REMOTE_PORT=8766
# bootout は登録が消えきる前に戻ることがあり、すぐ bootstrap すると「Bootstrap failed: 5」になる（2026-12-04 に Mac で起きた）。
# 消えるまで PAUSE 秒おきに WAIT_TRIES 回まで見て待つ。登録も BOOT_TRIES 回まで試す。
PAUSE=${KEIBA_AUTOSTART_PAUSE:-1}
WAIT_TRIES=10
BOOT_TRIES=3
valid_remote_name() {
  # plist のシェル引数に使う名前。ASCII の小文字・数字・ハイフン・点だけ受ける。
  case "$1" in
    ""|*[!abcdefghijklmnopqrstuvwxyz0123456789.-]*|.*|*.|-*|*-|*..*|*.-*|*-.*) return 1 ;;
    *.*) ;;
    *) return 1 ;;
  esac
  [ "${#1}" -le 253 ] || return 1
  NAME_REST=$1
  while :; do
    LABEL_PART=${NAME_REST%%.*}
    [ "${#LABEL_PART}" -le 63 ] || return 1
    case "$NAME_REST" in
      *.*) NAME_REST=${NAME_REST#*.} ;;
      *) return 0 ;;
    esac
  done
}
usage() {
  echo "使い方: sh $0 install [--lan | --tailscale 名前] / uninstall / status" >&2
  exit 2
}
# 登録の状態：loaded（入っている）／absent（入っていない）／unknown（調べられなかった）
job_state() {
  if OUT=$(launchctl print "gui/$(id -u)/$LABEL" 2>&1); then echo loaded; return; fi
  case "$OUT" in
    *"Could not find service"*|*"could not find service"*|*"No such process"*) echo absent ;;
    *) echo unknown ;;
  esac
}
# 登録が消えるまで待つ。消えたら 0、待ちきれなかったら 1
wait_gone() {
  TRY=0
  while [ "$(job_state)" != absent ]; do
    TRY=$((TRY + 1))
    [ "$TRY" -le "$WAIT_TRIES" ] || return 1
    sleep "$PAUSE"
  done
}
# plist を登録する。断られたら少し待って、BOOT_TRIES 回まで試す
bootstrap_plist() {
  TRY=1
  until launchctl bootstrap "gui/$(id -u)" "$1"; do
    [ "$TRY" -lt "$BOOT_TRIES" ] || return 1
    TRY=$((TRY + 1))
    sleep "$PAUSE"
  done
}
case "$1" in
install)
  APP_ARGS=""
  case "$#:${2:-}" in
    1:) ;;
    2:--lan) APP_ARGS=" --lan" ;;
    3:--tailscale)
      if ! valid_remote_name "$3"; then
        echo "--tailscale の後に Tailscale の名前（例：mac.tailXXXX.ts.net）を書いてね" >&2
        exit 2
      fi
      APP_ARGS=" --remote-port ${REMOTE_PORT} --remote-name $3"
      ;;
    *) usage ;;
  esac
  mkdir -p "$REPO/data/app" "$(dirname "$PLIST")"
  # 新しい plist は一時フォルダに書き、登録できてから置き換える（失敗したら今の plist をそのまま残す）
  TMPD=$(mktemp -d "${TMPDIR:-/tmp}/keiba-app.XXXXXX")
  NEW="$TMPD/$LABEL.plist"
  cat > "$NEW" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$LABEL</string>
<key>ProgramArguments</key><array><string>/bin/sh</string><string>-c</string><string>cd "$REPO" &amp;&amp; { bin/keiba app --help 2>/dev/null | grep -q -- --notify || { echo "確認アプリが無い版なので起動しない（ブランチを確認してね）"; exit 0; }; } &amp;&amp; exec bin/keiba app --notify${APP_ARGS} --port 8765</string></array>
<key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string></dict>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
<key>ThrottleInterval</key><integer>30</integer>
<key>StandardOutPath</key><string>$LOG</string>
<key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PL
  ST=$(job_state)
  if [ "$ST" = unknown ]; then
    rm -rf "$TMPD" || true
    echo "自動起動の状態を調べられなかったので、入れ直すのをやめたよ。今の plist はそのまま：${PLIST}" >&2
    exit 1
  fi
  if [ "$ST" = loaded ] && ! launchctl bootout "gui/$(id -u)/$LABEL"; then
    rm -rf "$TMPD" || true
    echo "今の自動起動を止められなかったよ（launchctl bootout が失敗）。今の plist はそのまま：${PLIST}" >&2
    exit 1
  fi
  if [ "$ST" = loaded ] && ! wait_gone; then
    rm -rf "$TMPD" || true
    echo "今の自動起動が止まりきらなかったよ（${WAIT_TRIES}回見て待った）。少し待ってから、もう一度 install してね。plist はそのまま：${PLIST}" >&2
    exit 1
  fi
  if ! bootstrap_plist "$NEW"; then
    rm -rf "$TMPD" || true
    echo "新しい設定で登録できなかったよ（launchctl bootstrap が失敗）。plist は前のまま：${PLIST}" >&2
    if [ "$ST" = loaded ] && [ -f "$PLIST" ]; then
      if bootstrap_plist "$PLIST"; then
        echo "前の設定で登録し直したよ" >&2
      else
        echo "前の設定でも登録し直せなかったよ。sh ${0} status で確認してね" >&2
      fi
    fi
    exit 1
  fi
  if ! mv "$NEW" "$PLIST"; then
    # 動いている設定とディスクの設定がずれないように、新しい登録を外して前の状態に戻す
    echo "新しい plist を置けなかったよ（${PLIST}）。新しい登録を外して前の状態に戻すね" >&2
    launchctl bootout "gui/$(id -u)/$LABEL" || echo "新しい登録を外せなかったよ。sh ${0} status で確認してね" >&2
    wait_gone || echo "新しい登録が止まりきらなかったよ。sh ${0} status で確認してね" >&2
    if [ "$ST" = loaded ] && [ -f "$PLIST" ]; then
      if bootstrap_plist "$PLIST"; then
        echo "前の設定で登録し直したよ" >&2
      else
        echo "前の設定でも登録し直せなかったよ。sh ${0} status で確認してね" >&2
      fi
    fi
    rm -rf "$TMPD" || true
    exit 1
  fi
  rm -rf "$TMPD" || true
  echo "自動起動を登録したよ：${PLIST}（起動の確認は sh $0 status。ログ ${LOG}）"
  ;;
uninstall)
  ST=$(job_state)
  if [ "$ST" = unknown ]; then
    echo "自動起動の状態を調べられなかったので、外すのをやめたよ。plist はそのまま：${PLIST}" >&2
    exit 1
  fi
  if [ "$ST" = loaded ] && ! launchctl bootout "gui/$(id -u)/$LABEL"; then
    echo "止められなかったよ（launchctl bootout が失敗）。plist はそのまま残した：${PLIST}" >&2
    exit 1
  fi
  if ! wait_gone; then
    echo "まだ止まっていない、または状態が分からないよ。plist はそのまま：${PLIST}" >&2
    exit 1
  fi
  if [ -f "$PLIST" ]; then
    if command -v trash >/dev/null; then trash "$PLIST"; else mv "$PLIST" "$HOME/.Trash/"; fi
  fi
  if [ -f "$PLIST" ]; then
    echo "plist をゴミ箱に移せなかったよ：${PLIST}" >&2
    exit 1
  fi
  echo "外したよ（plist はゴミ箱）"
  ;;
status)
  ST=$(job_state)
  if [ "$ST" = loaded ]; then
    echo "入っているよ：${PLIST}"
    launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E "^[[:space:]]*(state|pid) =" | head -2
    if [ "$(curl -s --max-time 2 "http://127.0.0.1:8765/app-id" 2>/dev/null)" = "keiba-confirm-app" ]; then
      echo "応答あり：http://127.0.0.1:8765/"
    else
      echo "まだ応答が無い、または別のものが応答しているよ（ログ ${LOG}）"
    fi
    if grep -q -- "--remote-port" "$PLIST" 2>/dev/null; then
      CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 -H "Host: 127.0.0.1:${REMOTE_PORT}" "http://127.0.0.1:${REMOTE_PORT}/races" 2>/dev/null || true)
      if [ "$CODE" = 401 ]; then
        echo "外から用の入口：http://127.0.0.1:${REMOTE_PORT}/（合言葉を求めている。Tailscale の serve の中継先）"
      else
        echo "外から用の入口が答えていないよ（HTTP ${CODE:-なし}。ログ ${LOG}）"
        exit 1
      fi
    fi
  elif [ "$ST" = absent ]; then
    echo "入っていないよ（自動起動は未登録）"
    exit 3
  else
    echo "状態を調べられなかったよ（launchctl print の失敗）" >&2
    exit 4
  fi
  ;;
*) usage ;;
esac
