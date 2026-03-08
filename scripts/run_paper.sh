#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

cd "$PROJECT_DIR"

# Check for uv
if ! command -v uv &> /dev/null; then
    echo "uv not found. Install it: curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi

# Copy .env if not present
if [ ! -f .env ]; then
    cp .env.example .env
    echo "Created .env from .env.example"
fi

# Install deps
echo "Installing dependencies..."
uv sync

# Run in paper mode
echo "Starting market maker in PAPER mode..."
MM_MODE=paper uv run python main.py --profile paper
