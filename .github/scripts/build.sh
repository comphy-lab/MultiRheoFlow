#!/bin/bash
# build.sh - Documentation build script for GitHub Pages
#
# Description:
#   Builds HTML documentation from source files using Pandoc and Basilisk's
#   literate-c processor. Creates a complete static site in .github/docs directory.
#
# Workflow:
#   1. Detect GitHub organization from git remote
#   2. Clone search database (optional, org-specific)
#   3. Set up Python virtual environment
#   4. Install dependencies from requirements.txt
#   5. Run generate_docs.py to build HTML pages
#   6. Clean HTML files (remove empty anchors)
#
# Usage:
#   .github/scripts/build.sh [--force-rebuild]
#
# Options:
#   --force-rebuild  Rebuild all HTML files even if source unchanged
#
# Author: Vatsal Sanjay
# Organization: CoMPhy Lab, Durham University

# Fail closed: any failing command, unset variable or failing pipeline stage
# aborts the build with a non-zero exit.
set -euo pipefail

# Initialize force_rebuild flag
FORCE_REBUILD=""

# Parse command line arguments
while [[ $# -gt 0 ]]; do
  case $1 in
    --force-rebuild)
      FORCE_REBUILD="--force-rebuild"
      shift
      ;;
    *)
      shift
      ;;
  esac
done

# Define the project root relative to the script location
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &> /dev/null && pwd)
PROJECT_ROOT=$(dirname "$(dirname "$SCRIPT_DIR")") # Go two levels up from script dir

# Change to project root to ensure paths work correctly
cd "$PROJECT_ROOT"

# Documentation output directory
DOCS_DIR="$PROJECT_ROOT/.github/docs"

# The search index is the committed, reviewed copy. It is updated only by
# .github/workflows/update-search.yml, which imports a pinned comphy-search
# revision through a reviewed pull request. Never fetch it at build time.
for SEARCH_INDEX in "$PROJECT_ROOT/.github/docs/assets/js/search_db.json"; do
    if [ -f "$SEARCH_INDEX" ]; then
        python3 "$PROJECT_ROOT/.github/scripts/validate-search-index.py" "$SEARCH_INDEX"
    fi
done
PYTHON_SCRIPT="$PROJECT_ROOT/.github/scripts/generate_docs.py"

# Function to display messages
function log_message() {
  echo "$(date +"%Y-%m-%d %H:%M:%S") - $1"
}

# Install required dependencies using a virtual environment
if [ -f "$PROJECT_ROOT/.github/scripts/requirements.txt" ]; then
  log_message "Setting up Python virtual environment..."

  # Create a venv directory if it doesn't exist
  VENV_DIR="$PROJECT_ROOT/.venv"

  # Check if virtual environment already exists
  if [ ! -d "$VENV_DIR" ]; then
    python3 -m venv "$VENV_DIR"
    log_message "Created new virtual environment in $VENV_DIR"
  else
    log_message "Using existing virtual environment in $VENV_DIR"
  fi

  # Activate the virtual environment
  set +u
  source "$VENV_DIR/bin/activate"
  set -u

  log_message "Installing Python dependencies in virtual environment..."
  pip install --upgrade pip
  pip install -r "$PROJECT_ROOT/.github/scripts/requirements.txt"

  # Don't deactivate here - keep the environment active for subsequent Python calls
  log_message "Dependencies installed successfully"
fi

# Generator-owned stamp, rewritten only at the end of a complete build.
BUILD_STAMP="$DOCS_DIR/.comphy-docs-sanitiser"
# Per-invocation completion token: generate_docs.py writes it to
# $COMPHY_DOCS_COMPLETION_FILE only after a complete build. A stamp left by an
# earlier or concurrent build cannot supply this run's random token.
COMPLETION_FILE=$(mktemp "${TMPDIR:-/tmp}/comphy-docs-complete.XXXXXX")
trap 'rm -f "$COMPLETION_FILE"' EXIT
COMPLETION_TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
export COMPHY_DOCS_COMPLETION_FILE="$COMPLETION_FILE" COMPHY_DOCS_COMPLETION_TOKEN="$COMPLETION_TOKEN"

# Run the documentation generation script
log_message "Starting documentation generation..."
generator_status=0
if [ -n "$FORCE_REBUILD" ]; then
  python3 "$PYTHON_SCRIPT" --force-rebuild || generator_status=$?
else
  python3 "$PYTHON_SCRIPT" || generator_status=$?
fi
if [ "$generator_status" -ne 0 ]; then
  log_message "Error: generate_docs.py failed (exit $generator_status); docs were not rebuilt."
  exit 1
fi

# generate_docs.py can give up without raising (missing Basilisk, failed
# install, missing template). Only this run's completion token, written just
# after the generator rewrites its stamp, proves that it finished; otherwise
# the old pages are still in place.
if [ ! -f "$BUILD_STAMP" ] || [ "$(cat "$COMPLETION_FILE")" != "$COMPLETION_TOKEN" ]; then
  log_message "Error: generate_docs.py exited 0 without completing the build (no completion token or no $BUILD_STAMP); docs were not rebuilt."
  exit 1
fi

# Clean HTML files to remove empty anchor tags
# Using fix_empty_anchors.py which is more targeted and preserves icons and other content
log_message "Cleaning HTML files to remove empty anchor tags..."
if ! python3 "$PROJECT_ROOT/.github/scripts/fix_empty_anchors.py" "$DOCS_DIR"; then
    log_message "Error: cleaning generated HTML failed."
    exit 1
fi

log_message "Documentation generated successfully in $DOCS_DIR"

# Check if docs directory exists
if [ ! -d "$DOCS_DIR" ]; then
    log_message "Error: Docs directory '$DOCS_DIR' not found after generation."
    exit 1
fi
