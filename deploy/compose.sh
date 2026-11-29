compose() {
  if [ -f "$DEPLOY_DIR/env/compose.override.yaml" ]; then
    docker compose -f "$COMPOSE_FILE" -f "$DEPLOY_DIR/env/compose.override.yaml" "$@"
  else
    docker compose -f "$COMPOSE_FILE" "$@"
  fi
}
