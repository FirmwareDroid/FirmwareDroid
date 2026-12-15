#!/bin/bash
# ==============================================================================
# FirmwareDroid - Comprehensive Static Analysis Integration Test Orchestrator
# ==============================================================================
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WEBCLIENT_DIR="$(cd "${SCRIPT_DIR}/../FMD-WebClient" 2>/dev/null && pwd || echo "${SCRIPT_DIR}/firmware-droid-client")"

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}======================================================================${NC}"
echo -e "${BLUE} FirmwareDroid Static Analysis Testing Framework                       ${NC}"
echo -e "${BLUE}======================================================================${NC}"

# Step 1: Healthcheck Container Stack
echo -e "\n${YELLOW}[Step 1/4] Verifying Docker Container Health...${NC}"
REQUIRED_CONTAINERS=("apk_scanner-worker-1" "backend-worker" "mongo-db-1" "redis")

for c in "${REQUIRED_CONTAINERS[@]}"; do
    if docker ps --format '{{.Names}}' | grep -q "$c"; then
        echo -e "  [✔] Container active: ${GREEN}$c${NC}"
    else
        echo -e "  [✘] Required container not running: ${RED}$c${NC}"
        echo -e "      Please start the stack with: docker compose up -d"
        exit 1
    fi
done

# Step 2: Critical Binary Preflight
echo -e "\n${YELLOW}[Step 2/4] Validating Critical Tool Binaries in Worker Container...${NC}"
docker compose exec -T apk_scanner-worker-1 bash -c '
    which strings >/dev/null && echo "  [✔] strings (binutils) detected in PATH" || { echo "  [✘] strings missing"; exit 1; }
    which semgrep >/dev/null && echo "  [✔] semgrep detected in PATH" || { echo "  [✘] semgrep missing"; exit 1; }
'

# Step 3: Backend Runtime & Schema Tests
echo -e "\n${YELLOW}[Step 3/4] Running Backend Scanner Matrix & Schema Tests...${NC}"
docker compose exec -T apk_scanner-worker-1 bash -c '
    cd /var/www/source
    python3 -m unittest tests.scanners.test_all_scanners
'
echo -e "  [✔] ${GREEN}Backend scanner unit & runtime test matrix passed.${NC}"

# Step 4: Frontend UI Report Render Tests
echo -e "\n${YELLOW}[Step 4/4] Running Frontend Report & Finding Views Tests...${NC}"
if [ -d "$WEBCLIENT_DIR" ]; then
    yarn --cwd "$WEBCLIENT_DIR" test src/components/report/scanner-views-integration.test.tsx
    echo -e "  [✔] ${GREEN}Frontend scanner views and integration tests passed.${NC}"
else
    echo -e "  [!] Skipping frontend tests: $WEBCLIENT_DIR not found"
fi

echo -e "\n${GREEN}======================================================================${NC}"
echo -e "${GREEN} All Static Analysis Test Suites Completed Successfully!              ${NC}"
echo -e "${GREEN}======================================================================${NC}"
