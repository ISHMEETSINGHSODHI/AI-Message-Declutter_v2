#!/usr/bin/env sh
# One-time setup: installs uv if needed, the right Python, and every dependency.
# Usage: ./setup.sh
set -e
cd "$(dirname "$0")"

if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv (Python package manager)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  # The installer puts uv in ~/.local/bin; make it visible to this script.
  export PATH="$HOME/.local/bin:$PATH"
fi

# Downloads Python 3.13 if missing, creates .venv and installs the exact
# versions pinned in uv.lock.
uv sync

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env from .env.example. Set SIE_API_KEY in it."
fi

echo
echo "Done. Run things with 'uv run', for example:"
echo "  uv run streamlit run app.py"
echo "  uv run python tests/run_all.py"
