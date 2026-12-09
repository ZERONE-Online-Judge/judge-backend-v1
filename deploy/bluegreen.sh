#!/usr/bin/env sh
set -eu

DEPLOY_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
COMPOSE_FILE="$DEPLOY_DIR/compose.backend.yaml"
UPSTREAM_FILE="$DEPLOY_DIR/nginx/api-upstream.conf"

. "$DEPLOY_DIR/compose.sh"

check_capacity() {
  compose config --format json | python3 "$DEPLOY_DIR/core_judge_tls.py"
  compose config --format json | python3 "$DEPLOY_DIR/package_operation_storage.py"
  postgres_limit=$(compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SHOW max_connections"')
  compose config --format json | python3 "$DEPLOY_DIR/capacity_budget.py" --max-connections "$postgres_limit"
}

usage() {
  cat <<'EOF'
Usage:
  ./bluegreen.sh status
  ./bluegreen.sh active
  ./bluegreen.sh check-capacity
  ./bluegreen.sh migrate
  ./bluegreen.sh start blue|green
  ./bluegreen.sh switch blue|green
  ./bluegreen.sh deploy blue|green
  ./bluegreen.sh stop blue|green

Deploy order:
  migrate -> start target api -> health check -> switch nginx upstream
EOF
}

normalize_color() {
  case "${1:-}" in
    blue|green) printf '%s\n' "$1" ;;
    *) echo "color must be blue or green" >&2; exit 2 ;;
  esac
}

active_color() {
  ensure_upstream_file
  sed -n 's/.*server api-\(blue\|green\):8000.*/\1/p' "$UPSTREAM_FILE" | head -n 1
}

ensure_upstream_file() {
  if [ ! -f "$UPSTREAM_FILE" ]; then
    write_upstream blue
  fi
}

write_upstream() {
  color=$(normalize_color "$1")
  tmp="$UPSTREAM_FILE.tmp"
  {
    echo "upstream api_backend {"
    echo "  server api-$color:8000;"
    echo "  keepalive 32;"
    echo "}"
  } > "$tmp"
  cat "$tmp" > "$UPSTREAM_FILE"
  rm -f "$tmp"
}

healthcheck() {
  color=$(normalize_color "$1")
  tries=0
  until compose exec -T "api-$color" python -c "import json, urllib.request; data=json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=5)); raise SystemExit(0 if data.get('data', {}).get('release_color') == '$color' else 1)" >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then
      echo "api-$color health check failed or release_color mismatch" >&2
      return 1
    fi
    sleep 1
  done
}

apply_nginx() {
  expected_color=$(normalize_color "${1:-}")
  sh "$DEPLOY_DIR/init-judge-tls.sh"
  # Validate the current files and synchronize mounts before switching. A Git
  # checkout can replace a file inode; binding the directory keeps reloads fresh.
  compose run --rm --no-deps nginx nginx -c /etc/nginx/zoj/nginx.conf -t
  compose run --rm --no-deps judge-gateway nginx -t
  compose up -d --no-deps nginx
  if ! compose exec -T nginx sh -c "grep -q 'server api-$expected_color:8000;' /etc/nginx/conf.d/api-upstream.conf"; then
    echo "nginx container does not see api-$expected_color upstream config" >&2
    return 1
  fi
  compose exec -T nginx nginx -c /etc/nginx/zoj/nginx.conf -t
  compose exec -T nginx nginx -c /etc/nginx/zoj/nginx.conf -s reload
  compose up -d --no-deps judge-gateway
  compose exec -T judge-gateway nginx -t
  compose exec -T judge-gateway nginx -s reload
}

cmd="${1:-}"
case "$cmd" in
  status)
    echo "active=$(active_color)"
    compose ps
    ;;
  active)
    active_color
    ;;
  check-capacity)
    check_capacity
    ;;
  migrate)
    compose run --rm migrate
    ;;
  start)
    color=$(normalize_color "${2:-}")
    check_capacity
    compose up -d --build "api-$color"
    healthcheck "$color"
    ;;
  switch)
    color=$(normalize_color "${2:-}")
    healthcheck "$color"
    write_upstream "$color"
    apply_nginx "$color"
    echo "active=$color"
    ;;
  stop)
    color=$(normalize_color "${2:-}")
    compose stop "api-$color"
    ;;
  deploy)
    color=$(normalize_color "${2:-}")
    check_capacity
    compose run --rm migrate
    compose up -d --build "api-$color"
    healthcheck "$color"
    write_upstream "$color"
    apply_nginx "$color"
    echo "active=$color"
    ;;
  *)
    usage
    exit 2
    ;;
esac
