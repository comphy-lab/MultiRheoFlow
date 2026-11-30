#!/usr/bin/env python3
"""
Documentation Generator for Basilisk-based CFD Projects.

This script generates HTML documentation from source files using Pandoc and
Basilisk's literate-c processor. It creates a complete static documentation
site with search functionality, syntax highlighting, and responsive design.

Features
--------
- Converts C/H files using Basilisk literate programming conventions
- Renders Python files with syntax highlighting
- Embeds Jupyter notebooks with nbconvert or nbviewer fallback
- Generates SEO metadata (description, keywords) automatically
- Creates navigation sidebar from directory structure
- Supports incremental builds (only rebuilds changed files)

Architecture
------------
The generation pipeline follows these stages:

1. ``validate_config()`` - Check dependencies (Basilisk, Pandoc, template)
2. ``find_source_files()`` - Discover all source files to process
3. ``process_*()`` - Convert each file type to intermediate Markdown/HTML
4. ``convert_to_html()`` - Run Pandoc with custom template
5. ``generate_index()`` - Create index.html with navigation sidebar

Supported File Types
--------------------
- ``.c``, ``.h`` - C source files (processed via literate-c)
- ``.py`` - Python scripts (syntax highlighted)
- ``.sh`` - Shell scripts (syntax highlighted)
- ``.sbatch`` - SLURM batch scripts (syntax highlighted)
- ``.ipynb`` - Jupyter notebooks (nbconvert or nbviewer embed)
- ``.params`` - Parameter files (INI-style highlighting)
- ``Makefile`` - Build files (syntax highlighted)

Dependencies
------------
Required:
    - Basilisk with darcsit/literate-c script
    - Pandoc for Markdown to HTML conversion
    - nh3: allowlist HTML sanitiser applied to all repository-derived HTML

Optional:
    - nbconvert: For local Jupyter notebook rendering
    - BeautifulSoup4: For enhanced notebook HTML processing

Usage
-----
::

    python generate_docs.py [--debug] [--force-rebuild]

Options:
    --debug          Enable verbose debug output
    --force-rebuild  Rebuild all HTML files even if source unchanged

Author: Vatsal Sanjay
Organization: CoMPhy Lab, Durham University
"""
import ast
import inspect
import base64, os, subprocess, re, shutil, argparse, html, json, secrets
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote as url_quote

import nh3

# Single sanitising path for repository-derived HTML (requires nh3; see
# requirements.txt). Import failure is fatal on purpose: never publish
# unsanitised pages.
from html_safety import escape_html, sanitize_html, script_json

try:
    from nbconvert import HTMLExporter
    NBCONVERT_AVAILABLE = True
except ImportError:
    NBCONVERT_AVAILABLE = False
    print("Warning: nbconvert not available. Notebook pages will show a static notice with links.")

try:
    from bs4 import BeautifulSoup, NavigableString, Tag
    BS4_AVAILABLE = True
except ImportError:
    BS4_AVAILABLE = False
    print("Warning: BeautifulSoup4 not available. Some notebook rendering features may be limited.")

# Parse args
parser = argparse.ArgumentParser(description='Generate docs from source files')
parser.add_argument('--debug', action='store_true', help='Enable debug output')
parser.add_argument('--force-rebuild', action='store_true', help='Force rebuild all HTML files')
args = parser.parse_args()
DEBUG = args.debug
FORCE_REBUILD = args.force_rebuild

def debug_print(msg):
    """
    Prints a debug message if debug mode is enabled.
    
    Args:
        msg: The message to print when debugging is active.
    """
    if DEBUG: print(msg)

def calculate_asset_prefix(output_path: Path, docs_dir: Path) -> str:
    """
    Returns the relative path prefix to reference assets from an HTML file based on its location within the documentation directory.
    
    Args:
        output_path: The path to the generated HTML file.
        docs_dir: The root directory of the documentation output.
    
    Returns:
        A string representing the relative path prefix (e.g., ".", "..", "../..") to use for asset references.
    """
    try:
        if output_path.name == "index.html" and output_path.parent == docs_dir:
            return "."
        depth = len(output_path.relative_to(docs_dir).parents) - 1
        return "." if depth <= 0 else "/".join([".."] * depth)
    except ValueError:
        return "."

def extract_seo_metadata(file_path: Path, content: str) -> Dict[str, str]:
    """
    Extracts SEO metadata such as description and keywords from file content.

    If embedded SEO metadata is present (as a JSON object in an HTML comment), it is parsed and sanitized. Otherwise, the function generates a description from the first paragraph or header and derives keywords from the filename and code patterns (functions, classes, includes). The resulting metadata is suitable for use in HTML meta tags.

    Args:
        file_path: Path to the source file.
        content: The content of the file as a string.

    Returns:
        A dictionary containing SEO metadata fields such as 'description' and 'keywords'.
    """
    metadata = {}
    
    # Check for embedded SEO metadata (used by Jupyter notebooks)
    seo_match = re.search(r'<!--SEO_METADATA:(.*?)-->', content)
    if seo_match:
        try:
            debug_print(f"Found embedded SEO metadata in {file_path}")
            embedded_metadata = json.loads(seo_match.group(1))
            if isinstance(embedded_metadata, dict):
                metadata.update(embedded_metadata)
                # Extra sanitization of description to be absolutely safe
                if "description" in metadata:
                    metadata["description"] = re.sub(r'<[^>]*>', '', metadata["description"])
                    metadata["description"] = re.sub(r'["\'\\\<>]', '', metadata["description"])
                return metadata
        except Exception as e:
            debug_print(f"Error parsing embedded SEO metadata: {e}")
    
    # Extract first paragraph as description (fallback for non-notebook files)
    desc_match = re.search(r'^\s*#\s*(.*?)\s*$\s*([a-zA-Z].*?)(?=^\s*#|\Z)',
                          content, re.MULTILINE | re.DOTALL)
    if desc_match:
        description = desc_match.group(2).strip()
        if not description or description.startswith(('```', '`', '#', '//')):
            description = desc_match.group(1).strip()

        # Clean up description and truncate to ~160 chars
        description = re.sub(r'[#`*_]', '', description)
        description = re.sub(r'\s+', ' ', description).strip()
        if len(description) > 160:
            description = description[:157] + "..."
        metadata["description"] = description

    # Extract keywords by analyzing content
    keywords = set()
    # Add filename-based keywords
    name_parts = file_path.stem.replace('_', ' ').replace('-', ' ').split()
    keywords.update([p.lower() for p in name_parts if len(p) > 3])

    # Add common technical terms if found in content
    tech_patterns = [
        r'function\s+([a-zA-Z_][a-zA-Z0-9_]*)',
        r'class\s+([a-zA-Z_][a-zA-Z0-9_]*)',
        r'def\s+([a-zA-Z_][a-zA-Z0-9_]*)',
        r'#include\s+["<]([^">]+)[">]'
    ]
    for pattern in tech_patterns:
        for match in re.finditer(pattern, content):
            if match.group(1) and len(match.group(1)) > 3:
                keywords.add(match.group(1).lower())

    # Format keywords as comma-separated string
    if keywords:
        metadata["keywords"] = ", ".join(sorted(list(keywords)[:10]))
    else:
        # Add default keywords if none were found
        metadata["keywords"] = "fluid dynamics, CFD, Basilisk, computational physics"

    # If no description was found, add a default one
    if "description" not in metadata:
        default_desc = f"Documentation for {file_path.stem.replace('_', ' ').replace('-', ' ')} in the CoMPhy Lab computational fluid dynamics framework."
        metadata["description"] = default_desc[:160]
        debug_print(f"Using fallback description for {file_path.name}: {default_desc[:50]}...")

    # Ensure description is safe for HTML attributes
    if "description" in metadata:
        # Remove HTML tags and replace quotes
        metadata["description"] = re.sub(r'<[^>]*>', '', metadata["description"])
        metadata["description"] = re.sub(r'"', '\'', metadata["description"])

        # Truncate if still too long
        if len(metadata["description"]) > 160:
            metadata["description"] = metadata["description"][:157] + "..."

    debug_print(f"Generated SEO metadata for {file_path.name}:")
    debug_print(f"  Description: '{metadata.get('description', 'None')}'")
    debug_print(f"  Keywords: '{metadata.get('keywords', 'None')}'")

    return metadata

def parse_git_remote() -> Tuple[str, str]:
    """
    Parses the git remote URL to extract GitHub organization and repository name.

    Supports both SSH (git@github.com:org/repo.git) and HTTPS (https://github.com/org/repo.git) formats.

    Returns:
        A tuple of (organization, repository_name). If parsing fails or git remote is not configured,
        returns ("comphy-lab", "unknown-repo") as fallback defaults.
    """
    try:
        result = subprocess.run(
            ['git', 'remote', 'get-url', 'origin'],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path(__file__).parent.parent.parent
        )
        remote_url = result.stdout.strip()
        debug_print(f"Git remote URL: {remote_url}")

        # Parse SSH format: git@github.com:org/repo.git
        ssh_match = re.match(r'git@github\.com:([^/]+)/(.+?)(?:\.git)?$', remote_url)
        if ssh_match:
            org = ssh_match.group(1)
            repo = ssh_match.group(2)
            debug_print(f"Parsed from SSH format: org={org}, repo={repo}")
            return (org, repo)

        # Parse HTTPS format: https://github.com/org/repo.git
        https_match = re.match(r'https://github\.com/([^/]+)/(.+?)(?:\.git)?$', remote_url)
        if https_match:
            org = https_match.group(1)
            repo = https_match.group(2)
            debug_print(f"Parsed from HTTPS format: org={org}, repo={repo}")
            return (org, repo)

        print(f"Warning: Could not parse git remote URL: {remote_url}")
        print("Using fallback values: org=comphy-lab, repo=unknown-repo")
        return ("comphy-lab", "unknown-repo")

    except subprocess.CalledProcessError as e:
        print(f"Warning: Could not get git remote URL: {e}")
        print("Using fallback values: org=comphy-lab, repo=unknown-repo")
        return ("comphy-lab", "unknown-repo")
    except Exception as e:
        print(f"Warning: Unexpected error parsing git remote: {e}")
        print("Using fallback values: org=comphy-lab, repo=unknown-repo")
        return ("comphy-lab", "unknown-repo")

# Configuration
REPO_ROOT = Path(__file__).parent.parent.parent
SOURCE_DIRS = ['src-local', 'simulationCases', 'postProcess']
DOCS_DIR = REPO_ROOT / '.github' / 'docs'
DOCS_RELATIVE_PATH = DOCS_DIR.relative_to(REPO_ROOT).as_posix()
DOCS_URL_FRAGMENT = f"/{DOCS_RELATIVE_PATH.strip('/')}/"
README_PATH = REPO_ROOT / 'README.md'
INDEX_PATH = DOCS_DIR / 'index.html'
BASILISK_DIR = REPO_ROOT / 'basilisk'
DARCSIT_DIR = BASILISK_DIR / 'src' / 'darcsit'
TEMPLATE_PATH = REPO_ROOT / '.github' / 'assets' / 'custom_template.html'
LITERATE_C_SCRIPT = DARCSIT_DIR / 'literate-c'
BASE_URL = "/"
CSS_PATH = REPO_ROOT / '.github' / 'assets' / 'css' / 'custom_styles.css'

# Get repository name from directory
REPO_NAME = REPO_ROOT.name

# Auto-detect GitHub organization and repository from git remote
GITHUB_ORG, GITHUB_REPO = parse_git_remote()
debug_print(f"Auto-detected: GitHub org={GITHUB_ORG}, repo={GITHUB_REPO}")

# GitHub Pages project site: org domain + repo path
BASE_DOMAIN = f"https://comphy-lab.org/{GITHUB_REPO}"

def extract_h1_from_readme(readme_path: Path) -> str:
    """
    Extracts the first H1 markdown header from a README file.
    
    If no H1 header is found or the file cannot be read, returns "Documentation".
    """
    try:
        with open(readme_path, 'r', encoding='utf-8') as f:
            content = f.read()
            h1_match = re.search(r'^# (.+)$', content, re.MULTILINE)
            if h1_match:
                return h1_match.group(1).strip()
            debug_print("Warning: No h1 heading found in README.md")
            return "Documentation"
    except Exception as e:
        print(f"Error reading README.md: {e}")
        return "Documentation"

# Dynamically get the wiki title from README.md
WIKI_TITLE = extract_h1_from_readme(README_PATH)

def process_template_for_assets(template_path: Path) -> str:
    """
    Reads and returns the content of the HTML template file for asset path processing.
    
    Args:
        template_path: Path to the HTML template file.
    
    Returns:
        The content of the template file as a string, or an empty string if an error occurs.
    """
    try:
        with open(template_path, 'r', encoding='utf-8') as f:
            template_content = f.read()
        print(f"Repository name: {REPO_NAME}")
        debug_print("Template processed for correct asset paths")
        return template_content
    except Exception as e:
        print(f"Error processing template: {e}")
        return ""

# Basilisk release installed for the docs build (unchanged pin), and the
# ref-locked installer that installs it. The installer is fetched by the commit
# behind release tag v2026-08-30 and verified by SHA-256 before it runs: the
# copies at earlier tags fail on a release with an empty patches/ folder, and
# the unified installer on main needs scripts/ files a lone download lacks.
BASILISK_RELEASE_REF = 'v2026-01-13'
BASILISK_INSTALLER_URL = (
    'https://raw.githubusercontent.com/comphy-lab/basilisk-C/'
    'c9af3a0de08c0862b7586fde17d8afc94479c31b/reset_install_basilisk-ref-locked.sh'
)
BASILISK_INSTALLER_SHA256 = '87e21c7b27577278b30214cdc0bd88b448484bda6826cefd569b89843580a034'
BASILISK_INSTALLER_MAX_BYTES = 1_000_000


def install_basilisk() -> bool:
    """
    Auto-install Basilisk from comphy-lab/basilisk-C at a pinned release.

    Downloads the pinned ref-locked installer, verifies its SHA-256 digest and
    runs it from memory in the repository root (no installer file is written),
    installing BASILISK_RELEASE_REF. Its $0 points into an empty temporary
    directory, so the installer resolves optional helpers there rather than
    sourcing files from this checkout; the install root stays REPO_ROOT.

    Returns:
        True if installation succeeded; False otherwise.
    """
    import hashlib
    import tempfile
    import urllib.error
    import urllib.request

    print("Basilisk not found. Installing from comphy-lab/basilisk-C...")

    try:
        request = urllib.request.Request(
            BASILISK_INSTALLER_URL, headers={'User-Agent': 'comphy-docs-build'})
        with urllib.request.urlopen(request, timeout=60) as response:
            installer = response.read(BASILISK_INSTALLER_MAX_BYTES + 1)
    except (OSError, urllib.error.URLError) as error:
        print(f"Failed to install basilisk: could not download installer: {error}")
        return False
    if len(installer) > BASILISK_INSTALLER_MAX_BYTES:
        print("Failed to install basilisk: installer exceeds size limit")
        return False
    digest = hashlib.sha256(installer).hexdigest()
    if digest != BASILISK_INSTALLER_SHA256:
        print("Failed to install basilisk: installer SHA-256 mismatch "
              f"(expected {BASILISK_INSTALLER_SHA256}, got {digest})")
        return False

    with tempfile.TemporaryDirectory(prefix='basilisk-installer-') as empty:
        # Not a file: the installer then keeps $PWD (REPO_ROOT) as install root.
        argv0 = os.path.join(empty, 'reset_install_basilisk-ref-locked.sh')
        result = subprocess.run(
            ['bash', '-c', installer.decode('utf-8'), argv0,
             f'--ref={BASILISK_RELEASE_REF}', '--hard'],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL,
        )
    if result.returncode != 0:
        print(f"Failed to install basilisk: installer exited {result.returncode}")
        return False
    if not LITERATE_C_SCRIPT.is_file():
        print(f"Failed to install basilisk: {LITERATE_C_SCRIPT} was not produced")
        return False

    print("Basilisk installed successfully.")
    return True

def validate_config() -> bool:
    """
    Validates the existence of essential directories and files required for documentation generation.

    Checks for the presence of core directories and files, processes the HTML template for Pandoc, and creates a temporary template file for use during conversion. Updates the global template path if successful.
    Auto-installs basilisk from comphy-lab/basilisk-C if not found.

    Returns:
        True if all required paths exist and the template is processed successfully; False otherwise.
    """
    global TEMPLATE_PATH

    # Check if basilisk needs to be installed
    if not LITERATE_C_SCRIPT.is_file():
        if not install_basilisk():
            return False

    essential_paths = [
        (BASILISK_DIR, "BASILISK_DIR"),
        (DARCSIT_DIR, "DARCSIT_DIR"),
        (TEMPLATE_PATH, "TEMPLATE_PATH"),
        (LITERATE_C_SCRIPT, "literate-c script")
    ]

    for path, name in essential_paths:
        if not (path.is_dir() if name.endswith("DIR") else path.is_file()):
            print(f"Error: {name} not found at {path}")
            return False
    
    processed_template = process_template_for_assets(TEMPLATE_PATH)
    if not processed_template:
        return False
        
    temp_template_path = TEMPLATE_PATH.with_suffix('.temp.html')
    
    if temp_template_path.exists():
        try:
            temp_template_path.unlink()
        except Exception as e:
            print(f"Warning: Could not delete existing temporary template: {e}")
    
    try:
        with open(temp_template_path, 'w', encoding='utf-8') as f:
            f.write(processed_template)
        TEMPLATE_PATH = temp_template_path
    except Exception as e:
        print(f"Error creating temporary template file: {e}")
        return False
    
    return True

def find_source_files(root_dir: Path, source_dirs: List[str]) -> List[Path]:
    """
    Finds all supported source files in the specified directories and root directory.

    Searches recursively within each source directory and non-recursively in the root directory for files with supported extensions (.c, .h, .py, .sh, .ipynb, .params) or named 'Makefile', excluding files ending with '.dat'.

    Args:
        root_dir: The root directory to search for source files.
        source_dirs: List of subdirectory names to search recursively.

    Returns:
        A sorted list of Paths to the discovered source files.
    """
    valid_exts = {'.c', '.h', '.py', '.sh', '.sbatch', '.ipynb', '.params'}
    valid_names = {'Makefile'}
    # Exclude 4-digit numeric case folders (e.g., simulationCases/1000/)
    numeric_case_pattern = re.compile(r'/\d{4}/')
    files = set()

    for dir_name in source_dirs:
        src_path = root_dir / dir_name
        if src_path.is_dir():
            for f in src_path.rglob('*'):
                if f.is_file():
                    # Skip files in numeric case folders
                    if numeric_case_pattern.search(str(f)):
                        continue
                    if f.name in valid_names:
                        files.add(f)
                    elif f.suffix in valid_exts and not f.name.endswith('.dat'):
                        files.add(f)

    # Search for .sh files and Makefiles in root directory
    for f in root_dir.iterdir():
        if f.is_file():
            if f.name in valid_names:
                files.add(f)
            elif f.suffix in valid_exts and not f.name.endswith('.dat'):
                files.add(f)

    return sorted(files)

def process_markdown_file(file_path: Path) -> str:
    """
    Reads and returns the content of a Markdown file for further processing or conversion.
    """
    with open(file_path, 'r', encoding='utf-8') as f:
        return f.read()

def process_shell_file(file_path: Path) -> str:
    """
    Reads a shell script file and returns its content as a Markdown-formatted bash code block.
    
    The script content is escaped to prevent Pandoc from interpreting shell variables or boolean assignments.
    """
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()
        # Escape any potential variables that could conflict with Pandoc
        content = content.replace("$", "\\$")
        # Escape variable assignments with true/false values
        content = content.replace("=true", "=\\true")
        content = content.replace("=false", "=\\false")
        return f"# {file_path.name}\n\n```bash\n{content}\n```"

def process_params_file(file_path: Path) -> str:
    """
    Reads a parameter configuration file and returns its content as a Markdown-formatted INI code block.

    Parameter files (.params) use key=value syntax with # for comments, similar to INI or shell configuration files.
    This format is used for simulation parameters in CoMPhy Lab Basilisk projects.
    """
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()
        # Escape any potential variables that could conflict with Pandoc
        content = content.replace("$", "\\$")
        # Use 'ini' syntax highlighting for key=value configuration files
        return f"# {file_path.name}\n\n```ini\n{content}\n```"

# Repository-local notebook policy (stricter than the reference sanitiser):
# the preview is rebuilt from a static allow-list, links are written as plain
# text, and the only image sources kept are inline data: figures, so a
# published preview never requests anything external. render_notebook_html
# then also passes the result through sanitize_html.
NOTEBOOK_STATIC_TAGS = frozenset({
    "a", "abbr", "b", "blockquote", "br", "caption", "code", "dd", "del",
    "div", "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3",
    "h4", "h5", "h6", "hr", "i", "img", "kbd", "li", "main", "ol", "p", "pre",
    "s", "samp", "small", "span", "strong", "sub", "sup", "table", "tbody",
    "td", "tfoot", "th", "thead", "tr", "ul", "var",
})
RASTER_DATA_URL = re.compile(r"data:image/(?:png|jpeg|gif|webp);base64,[a-zA-Z0-9+/=]+")
# SVG figures arrive as data: images from inline_svg_to_img; SVG loaded
# through <img> runs no script and fetches no external resource.
SVG_DATA_URL = re.compile(r"data:image/svg\+xml;base64,[a-zA-Z0-9+/=]+")


NOTEBOOK_VOID_TAGS = frozenset({"br", "hr", "img"})
NOTEBOOK_MAX_DEPTH = 100


def _notebook_image_src(src) -> Optional[str]:
    """Return an inline raster/SVG data URL with whitespace removed, else None."""
    if not isinstance(src, str):
        return None
    # Notebooks store base64 with line breaks, which a data URL ignores.
    src = "".join(src.split())
    if RASTER_DATA_URL.fullmatch(src) or SVG_DATA_URL.fullmatch(src):
        return src
    return None


def _notebook_text(value: str) -> str:
    """Escape text so it can only ever be text."""
    value = "".join(ch for ch in value if ch in "\n\t" or ord(ch) >= 32)
    return html.escape(value, quote=True).replace(chr(96), "&#96;")


def _notebook_attributes(tag) -> str:
    allowed = {"class", "title"}
    if tag.name in {"td", "th"}:
        allowed.update({"colspan", "rowspan", "scope"})
    if tag.name == "img":
        allowed.add("alt")
        src = _notebook_image_src(tag.attrs.get("src", ""))
        if src is not None:
            # Links are static text and nothing external is requested; only
            # inline figures survive.
            tag.attrs["src"] = src
            allowed.add("src")
    parts = []
    for name in sorted(allowed & set(tag.attrs)):
        value = tag.attrs[name]
        if isinstance(value, (list, tuple)):
            value = " ".join(str(item) for item in value)
        parts.append(f' {name}="{_notebook_text(str(value))}"')
    return "".join(parts)


def safe_notebook_preview(rendered: str) -> str:
    """Publish static notebook output only; requires BeautifulSoup.

    The parsed tree is never serialised by the parser. Output is rebuilt from
    scratch: an element is written only when its name is on the allow-list, with
    allow-listed attributes, and every text node is entity-escaped. Comments,
    CDATA, declarations, processing instructions and every other node type are
    dropped, as is any element not on the list together with its content. The
    list has no raw-text, foreign-content or template elements, so a browser
    reading the result cannot find markup the parser here did not see.
    """
    if not BS4_AVAILABLE:
        return ""
    soup = BeautifulSoup(rendered, "html.parser")
    fragment = soup.find("div", id="notebook-container")
    if fragment is None:
        fragment = soup.find("body")
    if fragment is None:
        return ""
    out = []
    visible = False
    # Explicit stack: hostile nesting must not exhaust recursion. An entry is
    # a node with its depth, or a closing tag (depth None) written here.
    stack = [(child, 1) for child in reversed(list(fragment.children))]
    while stack:
        node, depth = stack.pop()
        if depth is None:
            out.append(node)
        elif isinstance(node, Tag):
            if node.name not in NOTEBOOK_STATIC_TAGS or depth > NOTEBOOK_MAX_DEPTH:
                continue
            attributes = _notebook_attributes(node)
            if node.name == "img" and " src=" not in attributes:
                # No inline figure to show: drop the element, not just its source.
                continue
            visible = visible or node.name == "img"
            out.append(f"<{node.name}{attributes}>")
            if node.name not in NOTEBOOK_VOID_TAGS:
                stack.append((f"</{node.name}>", None))
                stack.extend((child, depth + 1) for child in reversed(list(node.children)))
        elif type(node) is NavigableString:
            # Exact type: Comment, CData, Doctype and the rest are subclasses.
            visible = visible or bool(str(node).strip())
            out.append(_notebook_text(str(node)))
    # Empty wrappers are not a preview; the caller then shows the notice.
    return "".join(out) if visible else ""


def _notebook_preview_without_parser(rendered: str) -> str:
    """Apply the same static allow-list with nh3 when BeautifulSoup is absent."""
    def _src_filter(tag, attribute, value):
        if attribute == "src":
            return _notebook_image_src(value) if tag == "img" else None
        return value

    cell_attributes = {"colspan", "rowspan", "scope"}
    return nh3.clean(
        rendered,
        tags=set(NOTEBOOK_STATIC_TAGS),
        clean_content_tags={"script", "style", "head", "title", "template", "iframe",
                            "object", "embed", "noscript", "textarea", "svg", "math"},
        attributes={"*": {"class", "title"}, "td": cell_attributes, "th": cell_attributes,
                    "img": {"alt", "src"}},
        attribute_filter=_src_filter,
        url_schemes={"data"},
        link_rel=None,
        strip_comments=True,
    ).strip()


NOTEBOOK_STYLE = """<style>
/* Additional styles for nbconvert output */
.nbconvert-rendered {
    max-width: 100%;
    overflow-x: auto;
    background: var(--notebook-bg);
    color: var(--notebook-fg);
}

.nbconvert-rendered .input_area {
    background: var(--code-block-bg);
    border: 1px solid var(--code-block-border);
    border-radius: 4px;
    padding: 5px;
    margin: 5px 0;
}

.nbconvert-rendered .output_area {
    margin: 10px 0;
    background: var(--notebook-bg);
}

.nbconvert-rendered pre {
    background: var(--code-block-bg);
    padding: 10px;
    border-radius: 4px;
    overflow-x: auto;
    color: var(--notebook-fg);
}

.nbconvert-rendered code {
    font-family: 'Consolas', 'Monaco', 'Courier New', monospace;
    background: var(--code-block-bg);
    color: var(--notebook-fg);
}

/* Use theme colors for notebook code blocks */
.nbconvert-rendered .highlight {
    background: var(--code-block-bg) !important;
}

.nbconvert-rendered .highlight pre {
    background: var(--code-block-bg) !important;
    color: var(--notebook-fg) !important;
}

/* Ensure input cells use theme colors */
.nbconvert-rendered .input {
    background: var(--notebook-bg);
}

.nbconvert-rendered .input_area pre {
    background: var(--code-block-bg) !important;
    color: var(--notebook-fg) !important;
}


/* Handle k3d and other widget placeholders */
.nbconvert-rendered .widget-area {
    background: #f0f0f0;
    border: 2px dashed #ccc;
    padding: 20px;
    text-align: center;
    margin: 10px 0;
    border-radius: 8px;
}

.nbconvert-rendered .widget-area::before {
    content: "Interactive widget - Please download the notebook or open in Colab to interact";
    color: #666;
    font-style: italic;
}
</style>"""

def notebook_dom_id(notebook_filename: str) -> str:
    """Return a DOM-id-safe token derived from a notebook filename."""
    token = re.sub(r'[^A-Za-z0-9_-]', '-', notebook_filename)
    return token or "notebook"


_SVG_TAG_RE = re.compile(r'<(/?)svg\b[^>]*?(/?)>', re.IGNORECASE)


def _top_level_svg_spans(text: str):
    """Yield (start, end) of complete top-level <svg> elements, honouring nesting."""
    depth, start = 0, None
    for m in _SVG_TAG_RE.finditer(text):
        closing, self_closing = m.group(1) == '/', m.group(2) == '/'
        if closing:
            if depth:
                depth -= 1
                if depth == 0:
                    yield start, m.end()
        elif self_closing:
            if depth == 0:
                yield m.start(), m.end()
        else:
            if depth == 0:
                start = m.start()
            depth += 1


# HTML serialisers (nbconvert's text/html path, html.parser) lowercase SVG's
# case-sensitive names; SVG in <img> is parsed as XML, so restore them.
_SVG_CAMEL_NAMES = (
    "allowReorder attributeName attributeType autoReverse baseFrequency baseProfile "
    "calcMode clipPathUnits contentScriptType contentStyleType diffuseConstant "
    "edgeMode externalResourcesRequired filterRes filterUnits glyphRef gradientTransform "
    "gradientUnits kernelMatrix kernelUnitLength keyPoints keySplines keyTimes "
    "lengthAdjust limitingConeAngle markerHeight markerUnits markerWidth maskContentUnits "
    "maskUnits numOctaves pathLength patternContentUnits patternTransform patternUnits "
    "pointsAtX pointsAtY pointsAtZ preserveAlpha preserveAspectRatio primitiveUnits refX refY "
    "repeatCount repeatDur requiredExtensions requiredFeatures specularConstant "
    "specularExponent spreadMethod startOffset stdDeviation stitchTiles surfaceScale "
    "systemLanguage tableValues targetX targetY textLength viewBox viewTarget "
    "xChannelSelector yChannelSelector zoomAndPan "
    "altGlyph altGlyphDef altGlyphItem animateColor animateMotion animateTransform "
    "clipPath feBlend feColorMatrix feComponentTransfer feComposite feConvolveMatrix "
    "feDiffuseLighting feDisplacementMap feDistantLight feDropShadow feFlood feFuncA feFuncB "
    "feFuncG feFuncR feGaussianBlur feImage feMerge feMergeNode feMorphology feOffset "
    "fePointLight feSpecularLighting feSpotLight feTile feTurbulence foreignObject glyphRef "
    "linearGradient radialGradient textPath"
).split()
_SVG_CAMEL_RE = re.compile(
    r'(?<=[<\s/])(' + '|'.join(sorted({n.lower() for n in _SVG_CAMEL_NAMES}, key=len, reverse=True)) + r')(?=[\s=/>])')
_SVG_CAMEL_MAP = {n.lower(): n for n in _SVG_CAMEL_NAMES}


def _restore_svg_case(svg: str) -> str:
    """Restore camelCase SVG element/attribute names inside tags only."""
    return re.sub(r'<[^>]+>', lambda t: _SVG_CAMEL_RE.sub(
        lambda m: _SVG_CAMEL_MAP[m.group(1)], t.group(0)), svg)


_FOREIGN_OBJECT_CHILD_RE = re.compile(
    r'(<foreignObject\b[^>]*>\s*<(?!/)[A-Za-z][\w-]*)(?![^>]*\bxmlns=)')


def inline_svg_to_img(fragment: str) -> str:
    """
    Replace inline ``<svg>`` notebook output (e.g. SVG matplotlib figures) with an
    ``<img>`` carrying a base64 ``data:image/svg+xml`` URL. SVG loaded through
    ``<img>`` never runs script, so plots survive the sanitiser inertly.

    Must run on the raw nbconvert string, before any HTML parser lowercases
    case-sensitive SVG names (viewBox, clipPath).
    """
    pieces, last = [], 0
    for start, end in _top_level_svg_spans(fragment):
        svg = _restore_svg_case(fragment[start:end])
        root_tag = svg[:svg.find('>') + 1]
        if 'xmlns=' not in root_tag:
            svg = svg.replace('<svg', '<svg xmlns="http://www.w3.org/2000/svg"', 1)
        # HTML-embedded SVG may use xlink: without declaring it; as a standalone
        # XML image the undeclared prefix would make the whole plot fail to parse.
        if 'xlink:' in svg and 'xmlns:xlink=' not in root_tag:
            svg = svg.replace('<svg', '<svg xmlns:xlink="http://www.w3.org/1999/xlink"', 1)
        # Inline, the HTML parser puts foreignObject content in the XHTML
        # namespace; as XML it would inherit SVG's, so declare it explicitly.
        svg = _FOREIGN_OBJECT_CHILD_RE.sub(r'\1 xmlns="http://www.w3.org/1999/xhtml"', svg)
        encoded = base64.b64encode(svg.encode('utf-8')).decode('ascii')
        pieces.append(fragment[last:start])
        pieces.append(f'<img src="data:image/svg+xml;base64,{encoded}" alt="SVG output">')
        last = end
    pieces.append(fragment[last:])
    return ''.join(pieces)


def render_notebook_html(file_path: Path) -> str:
    """
    Render a notebook with nbconvert and return sanitised HTML, or "" if unavailable.

    The ``#notebook-container`` (or ``<body>``) fragment is first rebuilt from
    the local static allow-list (``safe_notebook_preview``; nh3 with the same
    allow-list when BeautifulSoup is absent), then every branch goes through
    ``sanitize_html``; data: images are kept for plot output only. Failures are
    written to the build log and the page shows a generic notice.
    """
    if not NBCONVERT_AVAILABLE:
        return ""
    try:
        html_exporter = HTMLExporter()
        html_exporter.template_name = 'classic'
        (body, _resources) = html_exporter.from_filename(str(file_path))
    except Exception as e:
        print(f"  Warning: nbconvert failed for {file_path.name}: {type(e).__name__}: {e}")
        return ""

    body = inline_svg_to_img(body)
    if BS4_AVAILABLE:
        raw_fragment = safe_notebook_preview(body)
    else:
        debug_print(f"BeautifulSoup not available, applying the notebook allow-list with nh3 for {file_path.name}")
        raw_fragment = _notebook_preview_without_parser(body)
    if not raw_fragment:
        print(f"  Warning: no static preview produced for {file_path.name}")
        return ""

    safe_fragment = sanitize_html(raw_fragment, allow_data_images=True)
    # Code wrappers/link rewriting, then sanitise again (never transform final HTML).
    safe_fragment = sanitize_html(transform_python_shell_body(safe_fragment), allow_data_images=True)
    if not safe_fragment.strip():
        return ""
    debug_print(f"Successfully converted notebook {file_path.name} with nbconvert")
    return f'<div class="nbconvert-rendered">{safe_fragment}</div>'


def process_jupyter_notebook(file_path: Path) -> str:
    """
    Builds the trusted HTML body for a Jupyter notebook page.

    Uses nbconvert to render the notebook locally if available, otherwise shows a static
    notice with explicit links (no embedded frame). Notebook-derived strings are
    HTML-escaped and nbconvert output is
    sanitised, so the returned HTML is safe to place in the page template as-is.

    Args:
        file_path: Path to the Jupyter notebook file.

    Returns:
        An SEO-metadata comment followed by the notebook page body HTML.
    """
    notebook_filename = file_path.name
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            notebook_content = f.read()

        rel_path = file_path.relative_to(REPO_ROOT).parent
        notebook_path = notebook_filename if rel_path.as_posix() == '.' else f"{rel_path.as_posix()}/{notebook_filename}"

        notebook_title = " ".join(notebook_filename.split())
        notebook_description = ""
        notebook_features = []

        try:
            notebook_data = json.loads(notebook_content)
            for cell in notebook_data.get('cells', []):
                if cell.get('cell_type') == 'markdown':
                    source = ''.join(cell.get('source', []))
                    title_match = re.search(r'^#\s+(.+)$', source, re.MULTILINE)
                    if title_match:
                        notebook_title = title_match.group(1).strip()
                        desc_match = re.search(r'^#\s+.+\n\n(.+?)(?=\n\n|\Z)', source, re.DOTALL | re.MULTILINE)
                        if desc_match:
                            notebook_description = desc_match.group(1).strip()
                            features_match = re.findall(r'^\s*[\*\-\+]\s+(.+)$', source, re.MULTILINE)
                            if features_match:
                                notebook_features = [f.strip() for f in features_match[:3]]
                        break
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

        if not notebook_description:
            notebook_description = f"This notebook provides visualization and analysis related to {notebook_filename.split('.')[0].replace('-', ' ').replace('_', ' ')}."

        if not notebook_features:
            notebook_features = [
                "Visualization of data and results",
                "Analysis of simulation outputs",
                "Interactive exploration of parameters"
            ]

        notebook_description = re.sub(r'<[^>]*>', '', notebook_description)
        meta_safe_description = re.sub(r'[^\w\s.,;:!?()-]', '', notebook_description).strip()
        if len(meta_safe_description) > 160:
            meta_safe_description = meta_safe_description[:157] + "..."

        safe_title = escape_html(notebook_title)
        safe_description = escape_html(notebook_description)
        features_html = "\n".join(f'<li>{escape_html(feature)}</li>' for feature in notebook_features)

        # URLs: percent-encode path components, then escape for the attribute.
        quoted_path = url_quote(notebook_path, safe='/')
        quoted_repo = f"{url_quote(GITHUB_ORG, safe='')}/{url_quote(REPO_NAME, safe='')}"
        download_href = escape_html(url_quote(notebook_filename, safe=''))
        nbviewer_href = escape_html(f"https://nbviewer.org/github/{quoted_repo}/blob/main/{quoted_path}")
        colab_href = escape_html(f"https://colab.research.google.com/github/{quoted_repo}/blob/main/{quoted_path}")

        seo_metadata = {"title": notebook_title, "description": meta_safe_description}

        header_html = f"""<div class="jupyter-notebook-embed">
    <h2>Jupyter Notebook: {safe_title}</h2>

    <div class="notebook-action-buttons">
        <a href="{download_href}" download class="notebook-btn download-btn">
            <i class="fa-solid fa-download"></i> Download Notebook
        </a>
        <a href="{nbviewer_href}" target="_blank" rel="noopener noreferrer" class="notebook-btn view-btn">
            <i class="fa-solid fa-eye"></i> View in nbviewer
        </a>
        <a href="{colab_href}" target="_blank" rel="noopener noreferrer" class="notebook-btn colab-btn">
            <i class="fa-solid fa-play"></i> Open in Colab
        </a>
    </div>

    <div class="notebook-preview">
        <h3>About this notebook</h3>
        <p>{safe_description}</p>

        <h3>Key Features:</h3>
        <ul>
            {features_html}
        </ul>
    </div>
"""

        notebook_html_content = render_notebook_html(file_path)
        if notebook_html_content:
            body_html = f"""{header_html}
    <div class="notebook-tip">
        <p><strong>Tip:</strong> For the best interactive experience with 3D visualizations and widgets, download the notebook or open it in Google Colab.</p>
    </div>

    <!-- Locally Rendered Jupyter Notebook -->
    <div class="embedded-notebook">
        <h3>Notebook Content</h3>
        <div class="notebook-content-wrapper">
            {notebook_html_content}
        </div>
    </div>
</div>

{NOTEBOOK_STYLE}
"""
        else:
            # Repository-local policy: a static notice and explicit links, no
            # embedded third-party frame.
            dom_id = escape_html(notebook_dom_id(notebook_filename))
            body_html = f"""{header_html}
    <div class="notebook-tip">
        <p><strong>Tip:</strong> For the best interactive experience, download the notebook or open it in Google Colab.</p>
    </div>

    <div class="embedded-notebook" id="notebook-container-{dom_id}">
        <p>Static preview is unavailable. Use one of the explicit links above.</p>
    </div>
</div>
"""
        # script_json escapes <, > and &, so the comment cannot be closed early.
        return f"<!--SEO_METADATA:{script_json(seo_metadata)}-->\n" + body_html
    except Exception as e:
        # The page stays generic; the cause goes to the build log only.
        print(f"  Warning: notebook page failed for {file_path}: {type(e).__name__}: {e}")
        return "<h1>Notebook</h1>\n<p>Static preview is unavailable.</p>"


def process_python_file(file_path: Path) -> str:
    """
    Converts a Python source file into Markdown by extracting docstrings as prose and wrapping code sections in fenced code blocks.
    
    Args:
        file_path: Path to the Python source file.
    
    Returns:
        A Markdown-formatted string with docstrings as paragraphs and code as Python code blocks.
    """
    file_content = file_path.read_text(encoding="utf-8")

    try:
        tree = ast.parse(file_content)
    except SyntaxError as exc:
        debug_print(f"  [Debug] SyntaxError parsing {file_path}: {exc}")
        return f"# {file_path.name}\n\n```python\n{file_content}\n```"

    lines = file_content.split("\n")

    doc_blocks: List[Tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Expr):
            continue

        value = node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            start = node.lineno
            end = getattr(node, "end_lineno", node.lineno)
            doc_blocks.append((start, end, value.value))

    doc_blocks.sort(key=lambda block: block[0])

    def trim_blank_edges(segment: List[str]) -> List[str]:
        start = 0
        end = len(segment)
        while start < end and not segment[start].strip():
            start += 1
        while end > start and not segment[end - 1].strip():
            end -= 1
        return segment[start:end]

    processed_lines: List[str] = []
    current_line = 1  # 1-based

    def emit_code_segment(segment: List[str]) -> None:
        segment = trim_blank_edges(segment)
        if not any(line.strip() for line in segment):
            return
        processed_lines.append("```python")
        processed_lines.extend(segment)
        processed_lines.append("```")
        processed_lines.append("")

    for start, end, text in doc_blocks:
        if start < current_line:
            continue

        emit_code_segment(lines[current_line - 1 : start - 1])

        doc_text = inspect.cleandoc(text).strip()
        if doc_text:
            processed_lines.append(doc_text)
            processed_lines.append("")

        current_line = end + 1

    emit_code_segment(lines[current_line - 1 :])

    return "\n".join(processed_lines).rstrip() + "\n"

def process_c_file(file_path: Path, literate_c_script: Path) -> str:
    """
    Converts a C or C++ source file to Markdown using a literate-C preprocessor.
    
    Attempts to process the file with the specified literate-C script. If preprocessing fails,
    returns the file content wrapped in a Markdown C code block.
    """
    with open(file_path, 'r', encoding='utf-8') as f:
        file_content = f.read()
    
    markdown_content = f"""# {file_path.name}\n\n```c\n{file_content}\n```"""
    
    literate_c_cmd = [str(literate_c_script), str(file_path), '0']
    
    try:
        preproc_proc = subprocess.Popen(
            literate_c_cmd, 
            stdout=subprocess.PIPE, 
            stderr=subprocess.PIPE, 
            text=True, 
            encoding='utf-8'
        )
        content, stderr = preproc_proc.communicate()

        if preproc_proc.returncode == 0 and content.strip():
            return content.replace('~~~literatec', '~~~c')
        else:
            debug_print(f"  [Debug] Using simple markdown for {file_path} due to literate-c error: {stderr}")
            return markdown_content
            
    except Exception as e:
        debug_print(f"  [Debug] Using simple markdown for {file_path} due to error: {e}")
        return markdown_content

def prepare_pandoc_input(file_path: Path, literate_c_script: Path) -> str:
    """
    Prepares the content of a source file for Pandoc conversion based on its type.

    Selects the appropriate processing function for the given file, converting it to Markdown or HTML as needed for Pandoc input. Supports Markdown, Python, shell scripts, parameter files (.params), Jupyter notebooks, Makefiles, and C/C++ files.
    """
    file_suffix = file_path.suffix.lower()
    file_name = file_path.name

    if file_suffix == '.md':
        return process_markdown_file(file_path)
    elif file_suffix == '.py':
        return process_python_file(file_path)
    elif file_suffix == '.sh':
        return process_shell_file(file_path)
    elif file_suffix == '.sbatch':
        return process_shell_file(file_path)
    elif file_suffix == '.params':
        return process_params_file(file_path)
    elif file_suffix == '.ipynb':
        return process_jupyter_notebook(file_path)
    elif file_name == 'Makefile':
        return process_shell_file(file_path)
    else:  # C/C++ files
        return process_c_file(file_path, literate_c_script)

# Pages written by this sanitising generator carry this marker; incremental
# builds regenerate any existing page without it (pre-sanitiser output).
SANITISED_PAGE_MARKER = '<meta name="comphy-docs-sanitiser" content="1">'
# Generator-owned stamp written only after a complete sanitising build. Page
# bodies are repository-controlled (pre-sanitiser pages can contain the marker
# text), so an incremental build trusts existing pages only when this stamp
# matches; otherwise it forces a clean rebuild, which also drops orphaned
# legacy pages.
SANITISER_VERSION = '1'
SANITISER_STAMP = DOCS_DIR / '.comphy-docs-sanitiser'


def sanitised_output_trusted() -> bool:
    """True when DOCS_DIR was last fully built by this sanitiser version."""
    try:
        return SANITISER_STAMP.read_text(encoding='utf-8').strip() == SANITISER_VERSION
    except OSError:
        return False
PANDOC_MARKDOWN_FORMAT = 'markdown+smart+raw_html+tex_math_dollars'
PANDOC_INDEX_FORMAT = 'markdown+tex_math_dollars+raw_html'
_SEO_COMMENT_RE = re.compile(r'\A\s*<!--SEO_METADATA:.*?-->\s*', re.DOTALL)


def pandoc_fragment(markdown_input: str, input_format: str = PANDOC_MARKDOWN_FORMAT,
                    fragment_filter=None, body_transform=None) -> Optional[str]:
    """
    Converts repository Markdown to an HTML body fragment and sanitises it.

    raw_html stays enabled so READMEs and literate-C comments keep their
    inline HTML (figures, alignment, details blocks); the allowlist sanitiser,
    not the input format, is the trust boundary. Pandoc's ``{=html}`` raw
    blocks cannot be disabled through the input format either, so dropping
    raw_html alone would not be sufficient.

    Args:
        fragment_filter: Optional transform of the raw fragment applied BEFORE
            sanitising (e.g. Basilisk declaration anchors, whose ids come from a
            repository .tags file).
        body_transform: Optional regex-based body transformation (code-block
            wrappers, link and #include rewriting). Its output is sanitised again,
            so no transformation runs on the final HTML unsanitised.

    Returns:
        Sanitised HTML, or None if Pandoc fails.
    """
    cmd = ['pandoc', '-f', input_format, '-t', 'html5', '--mathjax']
    debug_print(f"  [Debug Pandoc] Fragment command: {' '.join(cmd)}")
    process = subprocess.run(cmd, input=markdown_input, text=True, capture_output=True)
    if process.returncode != 0:
        print(f"Error running pandoc: {process.stderr}")
        return None
    fragment = process.stdout
    if fragment_filter is not None:
        fragment = fragment_filter(fragment)
    fragment = sanitize_html(fragment)
    if body_transform is not None:
        fragment = sanitize_html(body_transform(fragment))
    return fragment


def render_page(body_html: str, output_html_path: Path, template_path: Path,
                variables: Dict[str, str], extra_args: Optional[List[str]] = None) -> bool:
    """
    Renders the page template around an already-safe HTML body.

    The template pass sees only a random placeholder, so repository content
    cannot set template variables through YAML metadata, and every ``-V``
    value is HTML-escaped (Pandoc inserts ``-V`` values verbatim).

    Args:
        body_html: Sanitised or generator-built HTML for ``$body$``.
        output_html_path: Path to write the generated HTML file.
        template_path: Path to the Pandoc HTML template.
        variables: Template variables (raw values; escaped here).
        extra_args: Extra Pandoc arguments (e.g. ``['-V', 'mathjax=null']``).

    Returns:
        True on success.
    """
    token = f"CoMPhyDocsBody{secrets.token_hex(16)}"
    cmd = ['pandoc', '-f', 'markdown', '-t', 'html5', '--standalone', '--mathjax',
           '--template', str(template_path)]
    for key, value in variables.items():
        cmd.extend(['-V', f'{key}={escape_html(value)}'])
    if extra_args:
        cmd.extend(extra_args)

    debug_print(f"  [Debug Pandoc] Template command: {' '.join(cmd)}")
    process = subprocess.run(cmd, input=token, text=True, capture_output=True)
    if process.returncode != 0:
        print(f"Error running pandoc: {process.stderr}")
        return False

    page = process.stdout
    placeholder = f"<p>{token}</p>"
    if page.count(placeholder) != 1:
        print(f"Error: template body placeholder not found exactly once for {output_html_path}")
        return False
    page = page.replace(placeholder, body_html)
    page = page.replace('</head>', f'  {SANITISED_PAGE_MARKER}\n</head>', 1)
    output_html_path.write_text(page, encoding='utf-8')
    return True


def run_pandoc(pandoc_input: str, output_html_path: Path, template_path: Path,
               base_url: str, wiki_title: str, page_url: str, page_title: str,
               asset_path_prefix: str, seo_metadata: Dict[str, str] = None,
               source_path: str = None, body_is_html: bool = False,
               fragment_filter=None, body_transform=None) -> bool:
    """
               Converts page content to standalone HTML using Pandoc and the project template.

               Repository Markdown is converted to a fragment and sanitised with
               ``sanitize_html`` before it is placed in the template. Only the
               generator's own notebook body (``body_is_html=True``, already escaped
               and sanitised by ``process_jupyter_notebook``) bypasses that step.

               Args:
                   pandoc_input: Markdown content to convert, or trusted body HTML.
                   output_html_path: Path to write the generated HTML file.
                   template_path: Path to the Pandoc HTML template.
                   base_url: Base URL for the documentation site.
                   wiki_title: Title of the wiki or documentation set.
                   page_url: URL of the current page.
                   page_title: Title of the current page.
                   asset_path_prefix: Relative path prefix for assets.
                   seo_metadata: Optional dictionary with SEO metadata (description, keywords, image).
                   source_path: Optional source file path for reference.
                   body_is_html: True only for generator-built notebook bodies.

               Returns:
                   True if the page was written, False otherwise.
               """
    if seo_metadata is None:
        seo_metadata = {}

    if body_is_html:
        body_html = _SEO_COMMENT_RE.sub('', pandoc_input, count=1)
    else:
        body_html = pandoc_fragment(pandoc_input, fragment_filter=fragment_filter,
                                    body_transform=body_transform)
        if body_html is None:
            return False

    variables = {
        'base': base_url,
        'wikititle': wiki_title,
        'pageUrl': page_url,
        'pagetitle': page_title,
        'reponame': REPO_NAME,
        'description': seo_metadata.get("description", ""),
        'keywords': seo_metadata.get("keywords", ""),
        'image': seo_metadata.get("image", ""),
        'asset_path_prefix': asset_path_prefix,
        'repo_name': REPO_NAME,
        'github_org': GITHUB_ORG,
        'github_repo': GITHUB_REPO,
        'base_domain': BASE_DOMAIN,
        'source_path': url_quote(source_path, safe='/') if source_path else "",
    }

    # For shell scripts and Jupyter notebooks, explicitly set mathjax to null to avoid template variable conflicts
    is_shell_script = output_html_path.name.endswith(('.sh.html', '.sbatch.html')) or output_html_path.name == 'Makefile.html'
    is_jupyter_html = output_html_path.name.endswith('.ipynb.html')
    extra_args = ['-V', 'mathjax=null'] if (is_shell_script or is_jupyter_html) else []

    return render_page(body_html, output_html_path, template_path, variables, extra_args)


def transform_python_shell_body(html_content: str) -> str:
    """
    Enhances HTML generated from Python or shell files for improved display and navigation.
    
    Wraps code blocks in container divs for styling, updates documentation links to use `.html` extensions, removes dynamic path resolution scripts, and injects a JavaScript variable with the repository name into the HTML body.
    
    Note: HTML cleaning (removal of empty anchor tags) is now handled by the separate clean_html.py script.
    
    Args:
        html_content: The HTML content to be post-processed.
    
    Returns:
        The processed HTML content with enhanced formatting and navigation.
    """
    # Wrap code blocks with container divs
    def wrap_pre_code(match):
        """
        Wraps a matched <pre><code> HTML block in a container div for styling.
        
        Args:
            match: A regex match object containing a <pre><code> HTML block.
        
        Returns:
            The HTML block wrapped in a div with class "code-block-container".
        """
        return f'<div class="code-block-container">{match.group(0)}</div>'
    
    processed_html = re.sub(
        r'<pre[^>]*><code[^>]*>.*?</code></pre>', 
        wrap_pre_code, 
        html_content, 
        flags=re.DOTALL | re.IGNORECASE
    )
    
    def wrap_source_code(match):
        """
        Wraps matched source code in a div container for styling.
        
        Args:
            match: A regex match object containing the code block as group 1.
        
        Returns:
            The code block wrapped in a div with class "code-block-container".
        """
        return f'<div class="code-block-container">{match.group(1)}</div>'
    
    processed_html = re.sub(
        r'<div class="sourceCode" id="cb\d+"[^>]*>(.*?)</div>', 
        wrap_source_code, 
        processed_html, 
        flags=re.DOTALL | re.IGNORECASE
    )
    
    # Fix links to docs by adding .html extension
    def fix_doc_links(match):
        """
        Appends '.html' to local documentation links in HTML anchor tags if missing.
        
        This function is intended for use as a replacement callback in regular expression operations. It modifies anchor tags so that links to source files (with extensions .c, .h, .py, .sh, .md) are updated to point to their corresponding HTML documentation, unless the link is already external, an anchor, or already ends with '.html'.
        """
        link_tag = match.group(0)
        href_match = re.search(r'href="([^"]+)"', link_tag)
        
        if href_match:
            href = href_match.group(1)
            if (href.startswith('http') or href.startswith('https') or 
                href.startswith('#') or href.endswith('.html')):
                return link_tag
                
            if re.search(r'\.(c|h|py|sh|sbatch|md)$', href):
                return re.sub(r'href="([^"]+)"', f'href="{href}.html"', link_tag)
        
        return link_tag
    
    processed_html = re.sub(
        r'<a[^>]+href="[^"]+"[^>]*>[^<]+</a>',
        fix_doc_links,
        processed_html
    )
    
    return processed_html


def post_process_python_shell_html(html_content: str) -> str:
    """
    Page-level clean-up after templating: drops the template's dynamic-path
    scripts and injects the repository metadata script. Body transformations
    live in ``transform_python_shell_body`` and run before the final sanitise.
    """
    processed_html = html_content
    # Remove dynamic path related scripts
    processed_html = re.sub(r'<script[^>]*>\s*// Dynamic base path resolution.*?</script>', '', processed_html, flags=re.DOTALL)
    processed_html = re.sub(r'<script[^>]*>\s*// Helper function to create dynamic asset paths.*?</script>', '', processed_html, flags=re.DOTALL)
    processed_html = re.sub(r'<script[^>]*>\s*window\.basePath\s*=.*?</script>', '', processed_html, flags=re.DOTALL)
    processed_html = re.sub(r'<script[^>]*>\s*function\s+assetPath.*?</script>', '', processed_html, flags=re.DOTALL)

    # Add repository and organization metadata variables
    repo_script = f'''
<script>
window.repoName = {script_json(REPO_NAME)};
window.githubOrg = {script_json(GITHUB_ORG)};
window.baseDomain = {script_json(BASE_DOMAIN)};
</script>
'''
    processed_html = re.sub(r'<body[^>]*>', lambda m: m.group(0) + repo_script, processed_html)

    return processed_html

def run_awk_post_processing(html_content: str, file_path: Path, 
                           repo_root: Path, darcsit_dir: Path) -> str:
    """
                           Runs an AWK script to add declaration anchors to HTML content generated from C files.
                           
                           Args:
                               html_content: The HTML content to process.
                               file_path: Path to the original C source file.
                               repo_root: Path to the repository root for relative path resolution.
                               darcsit_dir: Path to the directory containing the AWK script.
                           
                           Returns:
                               The post-processed HTML content with declaration anchors added.
                           
                           Raises:
                               FileNotFoundError: If the required AWK script is not found.
                               RuntimeError: If the AWK post-processing fails.
                           """
    decl_anchors_script = darcsit_dir / 'decl_anchors.awk'
    if not decl_anchors_script.is_file():
        raise FileNotFoundError(f"decl_anchors.awk script not found at {decl_anchors_script}")
    
    try:
        relative_tags_path = file_path.relative_to(repo_root).with_suffix(file_path.suffix + '.tags')
    except ValueError:
        print(f"Error: {file_path} is not under repository root {repo_root}")
        return html_content
    temp_output_path = Path(f"{file_path}.temp.html")
    
    try:
        with open(temp_output_path, 'w', encoding='utf-8') as f_out:
            postproc_cmd = ['awk', '-v', f'tags={relative_tags_path}', '-f', str(decl_anchors_script)]
            postproc_proc = subprocess.Popen(
                postproc_cmd, 
                stdin=subprocess.PIPE, 
                stdout=f_out, 
                stderr=subprocess.PIPE, 
                text=True, 
                encoding='utf-8'
            )
            _, stderr = postproc_proc.communicate(input=html_content)

            if postproc_proc.returncode != 0:
                raise RuntimeError(f"Awk post-processing failed: {stderr}")
        
        with open(temp_output_path, 'r', encoding='utf-8') as f:
            processed_content = f.read()
        
        return processed_content
    finally:
        if temp_output_path.exists():
            temp_output_path.unlink()

def transform_c_body(html_content: str, file_path: Path,
                     repo_root: Path, darcsit_dir: Path, docs_dir: Path) -> str:
    """
                      Post-processes HTML generated from C or C++ source files for enhanced documentation.
                      
                      Removes trailing line numbers, wraps code blocks in container divs for styling, and converts `#include` statements into links to local documentation or the Basilisk source if unavailable locally. Cleans out dynamic path resolution scripts and injects a JavaScript variable with the repository name into the HTML body.
                      
                      Note: HTML cleaning (removal of empty anchor tags) is now handled by the separate clean_html.py script.
                      
                      Args:
                          html_content: The HTML content to process.
                          file_path: Path to the original source file.
                          repo_root: Path to the repository root.
                          darcsit_dir: Path to the Darcsit directory.
                          docs_dir: Path to the documentation output directory.
                      
                      Returns:
                          The post-processed HTML content as a string.
                      """
    # Remove trailing line numbers
    cleaned_html = re.sub(
        r'(\s*(?:<span class="[^"]*">\s*\d+\s*</span>|\s+\d+)\s*)+(\s*</span>)', 
        r'\2', 
        html_content
    )
    
    # Wrap code blocks with container divs
    def wrap_pre_code(match):
        """
        Wraps a matched code block in a container div for styling.
        
        Args:
            match: A regex match object representing a code block.
        
        Returns:
            The HTML string with the code block wrapped in a div.
        """
        return f'<div class="code-block-container">{match.group(0)}</div>'
    
    cleaned_html = re.sub(
        r'<pre[^>]*><code[^>]*>.*?</code></pre>', 
        wrap_pre_code, 
        cleaned_html, 
        flags=re.DOTALL | re.IGNORECASE
    )
    
    def wrap_source_code(match):
        """
        Wraps matched source code in a div container for styling.
        
        Args:
            match: A regex match object containing the code block as group 1.
        
        Returns:
            The code block wrapped in a div with class "code-block-container".
        """
        return f'<div class="code-block-container">{match.group(1)}</div>'
    
    cleaned_html = re.sub(
        r'<div class="sourceCode" id="cb\d+"[^>]*>(.*?)</div>', 
        wrap_source_code, 
        cleaned_html, 
        flags=re.DOTALL | re.IGNORECASE
    )
    
    # Add links to #include statements
    def create_include_link(match):
        """
        Generates an HTML link for a C/C++ #include statement, pointing to local documentation if available or to the Basilisk source otherwise.
        
        Args:
            match: A regex match object capturing the include statement components.
        
        Returns:
            An HTML anchor tag wrapping the original include span, linking to the appropriate documentation or source file.
        """
        prefix = match.group(1)
        span_tag_open = match.group(2)
        filename = match.group(3)
        span_tag_close = match.group(4)
        # group(3) is HTML text from sanitised output; recover the plain name
        # for URL/attribute use and keep the original markup for display.
        display_filename = filename
        filename = html.unescape(re.sub(r'<[^>]*>', '', filename))
        
        original_span_tag = f'{span_tag_open}&quot;{display_filename}&quot;{span_tag_close}'
        
        check_filename = filename.split('/')[-1]
        local_file_path = repo_root / 'src-local' / check_filename
        
        if local_file_path.is_file():
            target_html_path = (docs_dir / 'src-local' / check_filename).with_suffix(local_file_path.suffix + '.html')
            try:
                relative_link = os.path.relpath(target_html_path, start=file_path.parent)
                link_url = relative_link.replace('\\', '/')
                link_url = link_url.replace(DOCS_URL_FRAGMENT, '/')
            except ValueError:
                link_url = target_html_path.as_uri()
            link_title = f"Link to local documentation for {filename}"
        else:
            link_url = f"https://basilisk.fr/src/{url_quote(filename, safe='/')}"
            link_title = f"Link to Basilisk source for {filename}"
        
        return (f'{prefix}<a href="{escape_html(link_url)}" '
                f'title="{escape_html(link_title)}">{original_span_tag}</a>')
    
    include_pattern = r'(<span class="pp">#include\s*</span>)(<span class=\"im\">)(?:\"|&quot;)(.*?)(?:\"|&quot;)(</span>)'
    cleaned_html = re.sub(include_pattern, create_include_link, cleaned_html, flags=re.DOTALL)
    
    return cleaned_html


def post_process_c_html(html_content: str) -> str:
    """
    Page-level clean-up after templating for C/H pages (template scripts and
    repository metadata). Body transformations live in ``transform_c_body``.
    """
    cleaned_html = html_content
    # Remove script tags related to dynamic paths
    cleaned_html = re.sub(r'<script[^>]*>\s*// Dynamic base path resolution.*?</script>', '', cleaned_html, flags=re.DOTALL)
    cleaned_html = re.sub(r'<script[^>]*>\s*// Helper function to create dynamic asset paths.*?</script>', '', cleaned_html, flags=re.DOTALL)
    cleaned_html = re.sub(r'<script[^>]*>\s*window\.basePath\s*=.*?</script>', '', cleaned_html, flags=re.DOTALL)
    cleaned_html = re.sub(r'<script[^>]*>\s*function\s+assetPath.*?</script>', '', cleaned_html, flags=re.DOTALL)

    # Add repository and organization metadata variables
    repo_script = f'''
<script>
window.repoName = {script_json(REPO_NAME)};
window.githubOrg = {script_json(GITHUB_ORG)};
window.baseDomain = {script_json(BASE_DOMAIN)};
</script>
'''
    cleaned_html = re.sub(r'<body[^>]*>', lambda m: m.group(0) + repo_script, cleaned_html)

    return cleaned_html

def insert_css_link_in_html(html_file_path: Path, css_path: Path, is_root: bool = True) -> bool:
    """
    Inserts a CSS link tag into the <head> section of an HTML file.
    
    If the <head> tag is missing, creates a minimal HTML structure with the CSS link included. Returns True on success, or False if an error occurs.
    """
    try:
        with open(html_file_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        css_name = str(Path(css_path).name)
        css_link = f'<link href="{css_name}" rel="stylesheet" type="text/css" />' if is_root else \
                  f'<link href="../{css_name}" rel="stylesheet" type="text/css" />'
        
        if f'link href="{css_name}"' in content or f'link href="../{css_name}"' in content:
            return True
        
        head_end_idx = content.find('</head>')
        if head_end_idx == -1:
            head_start_idx = content.find('<head>')
            if head_start_idx != -1:
                modified_content = content[:head_start_idx + 6] + '\n    ' + css_link + content[head_start_idx + 6:]
            else:
                debug_print(f"Warning: No head tag found in {html_file_path}, creating complete HTML structure")
                modified_content = f"""<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
    <meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
    {css_link}
</head>
<body>
{content}
</body>
</html>"""
        else:
            modified_content = content[:head_end_idx] + '    ' + css_link + '\n    ' + content[head_end_idx:]
        
        with open(html_file_path, 'w', encoding='utf-8') as f:
            f.write(modified_content)
        
        return True
    except Exception as e:
        print(f"Error inserting CSS link in {html_file_path}: {e}")
        return False

def insert_javascript_in_html(html_file_path: Path) -> bool:
    """
    Inserts inline JavaScript into an HTML file to add copy-to-clipboard buttons on code blocks.
    
    Adds a "Copy" button to each code block container, enabling users to copy code snippets to the clipboard. If the HTML file lacks a <body> tag, a minimal HTML structure is created. Returns True if the script is inserted or already present, False on error.
    """
    try:
        with open(html_file_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # JS for copy functionality
        copy_js = '''
<script type="text/javascript">
document.addEventListener('DOMContentLoaded', function() {
    // Add copy button to each code block container
    const codeBlocks = document.querySelectorAll('.code-block-container pre');
    codeBlocks.forEach(function(codeBlock, index) {
        // Create button element
        const button = document.createElement('button');
        button.className = 'copy-button';
        button.textContent = 'Copy';
        button.setAttribute('aria-label', 'Copy code to clipboard');
        button.setAttribute('data-copy-state', 'copy');
        
        // Get the code block container (parent of the pre)
        const container = codeBlock.parentNode;
        
        // Add the button to the container
        container.appendChild(button);
        
        // Set up click event
        button.addEventListener('click', async function() {
            const codeText = codeBlock.textContent;
            
            try {
                // Try to use the modern clipboard API first
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(codeText);
                    updateButtonState(button, 'success');
                } else {
                    // Fall back to the deprecated execCommand method
                    const textarea = document.createElement('textarea');
                    textarea.value = codeText;
                    textarea.style.position = 'fixed';  // Prevent scrolling to the bottom
                    document.body.appendChild(textarea);
                    textarea.select();
                    
                    const successful = document.execCommand('copy');
                    document.body.removeChild(textarea);
                    
                    if (successful) {
                        updateButtonState(button, 'success');
                    } else {
                        updateButtonState(button, 'error');
                    }
                }
            } catch (err) {
                console.error('Copy failed:', err);
                updateButtonState(button, 'error');
            }
        });
    });
    
    // Function to update button state
    function updateButtonState(button, state) {
        if (state === 'success') {
            button.textContent = 'Copied!';
            button.classList.add('copied');
        } else if (state === 'error') {
            button.textContent = 'Error!';
            button.classList.add('error');
        }
        
        // Reset button state after 2 seconds
        setTimeout(function() {
            button.textContent = 'Copy';
            button.classList.remove('copied', 'error');
        }, 2000);
    }
});
</script>
        '''
        
        if 'class="copy-button"' in content:
            return True
        
        body_end_idx = content.find('</body>')
        if body_end_idx == -1:
            body_start_idx = content.find('<body>')
            if body_start_idx != -1:
                modified_content = content + copy_js
            else:
                debug_print(f"Warning: No body tag found in {html_file_path}, creating complete HTML structure")
                modified_content = f"""<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml">
<head>
    <meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
</head>
<body>
{content}
{copy_js}
</body>
</html>"""
        else:
            modified_content = content[:body_end_idx] + copy_js + content[body_end_idx:]
        
        with open(html_file_path, 'w', encoding='utf-8') as f:
            f.write(modified_content)
        
        return True
    except Exception as e:
        print(f"Error inserting JavaScript in {html_file_path}: {e}")
        return False

def process_file_with_page2html_logic(file_path: Path, output_html_path: Path, repo_root: Path, 
                                     basilisk_dir: Path, darcsit_dir: Path, template_path: Path, 
                                     base_url: str, wiki_title: str, literate_c_script: Path, docs_dir: Path) -> bool:
    """
                                     Converts a source file to an HTML documentation page with type-specific post-processing.
                                     
                                     Handles copying Jupyter notebooks, prepares input for Pandoc conversion, extracts SEO metadata, and applies appropriate post-processing for Python, shell, Markdown, Jupyter, or C/C++ files. Inserts JavaScript for code block copy functionality. Returns True on success, False on error.
                                     """
    
    # Markup clean-up before Pandoc. This is NOT a security control: all
    # repository-derived HTML is sanitised by html_safety.sanitize_html.
    def sanitize_pandoc_input(input_content: str) -> str:
        """
        Pre-processes Pandoc input to avoid malformed anchors in the output HTML.
        Security filtering happens after conversion, in ``pandoc_fragment``.
        """
        # Convert self-closing a tags to proper a tags to avoid malformed HTML after conversion
        input_content = re.sub(r'<a([^>]*)/>',
                              r'<a\1></a>',
                              input_content)
        
        # Escape or convert script blocks in code examples to avoid JavaScript syntax errors  
        def escape_script_blocks(match):
            html_content = match.group(1)
            # Replace any potential anchor tags in script examples with harmless placeholders
            html_content = re.sub(r'<a\s+[^>]*>\s*</a>',
                                '/* anchor tag removed */',
                                html_content)
            return f"{html_content}"
            
        input_content = re.sub(r'```html(.*?)```',
                              escape_script_blocks,
                              input_content,
                              flags=re.DOTALL)
                              
        return input_content
    
    print(f"  Processing {file_path.relative_to(repo_root)} -> {output_html_path.relative_to(docs_dir)}")

    try:
        # Handle Jupyter notebook special case
        is_jupyter_notebook = file_path.suffix.lower() == '.ipynb'
        if is_jupyter_notebook:
            notebook_dest = output_html_path.parent / file_path.name
            try:
                shutil.copy2(file_path, notebook_dest)
                print(f"  Copied notebook {file_path.name} to {notebook_dest.relative_to(docs_dir)}")
            except Exception as e:
                print(f"  Warning: Failed to copy notebook file: {e}")
        
        # Prepare pandoc input
        pandoc_input_content = prepare_pandoc_input(file_path, literate_c_script)
        
        # Markup clean-up (notebook bodies are generator-built HTML)
        if not is_jupyter_notebook:
            pandoc_input_content = sanitize_pandoc_input(pandoc_input_content)
        
        # Calculate relative URL path
        page_url = (base_url + output_html_path.relative_to(docs_dir).as_posix()).replace('//', '/')
        
        # Clean up page title
        page_title = file_path.relative_to(repo_root).as_posix().strip('- \t')
        
        # Debug info
        print(f"Processing file: {file_path.name} with REPO_NAME={REPO_NAME}")
        
        # Get SEO metadata
        seo_metadata = extract_seo_metadata(file_path, pandoc_input_content)
        
        # Calculate asset path prefix
        asset_path_prefix = calculate_asset_prefix(output_html_path, docs_dir)
        
        # Get source path relative to repo root
        source_path = file_path.relative_to(repo_root).as_posix()
        
        # Basilisk declaration anchors (C/H only) are added to the raw fragment so
        # the sanitiser sees them; their ids come from the repository .tags file.
        is_c_like = file_path.suffix.lower() in {'.c', '.h'} or (
            not is_jupyter_notebook and file_path.suffix.lower() not in
            {'.md', '.py', '.sh', '.sbatch', '.params'} and file_path.name != 'Makefile')
        declaration_anchor_filter = (
            (lambda fragment: run_awk_post_processing(fragment, file_path, repo_root, darcsit_dir))
            if is_c_like else None)

        if is_c_like:
            body_transform = lambda fragment: transform_c_body(
                fragment, file_path, repo_root, darcsit_dir, docs_dir)
        elif is_jupyter_notebook:
            body_transform = None  # applied inside render_notebook_html
        else:
            body_transform = transform_python_shell_body

        # Run pandoc for conversion
        if not run_pandoc(
            pandoc_input_content, 
            output_html_path, 
            template_path, 
            base_url, 
            wiki_title, 
            page_url, 
            page_title,
            asset_path_prefix,
            seo_metadata,
            source_path,
            body_is_html=is_jupyter_notebook,
            fragment_filter=declaration_anchor_filter,
            body_transform=body_transform,
        ):
            print(f"  Error: failed to render {file_path}")
            return False
        
        # Determine file type for post-processing
        is_python_file = file_path.suffix.lower() == '.py'
        is_shell_file = file_path.suffix.lower() in {'.sh', '.sbatch'}
        is_params_file = file_path.suffix.lower() == '.params'
        is_markdown_file = file_path.suffix.lower() == '.md'

        # Apply appropriate post-processing
        if is_python_file or is_shell_file or is_params_file or is_markdown_file or is_jupyter_notebook:
            with open(output_html_path, 'r', encoding='utf-8') as f:
                html_content = f.read()
            
            processed_html = post_process_python_shell_html(html_content)
            
            with open(output_html_path, 'w', encoding='utf-8') as f:
                f.write(processed_html)
        else:
            # For C/C++ files
            with open(output_html_path, 'r', encoding='utf-8') as f:
                html_content = f.read()
            
            # Declaration anchors were added before sanitisation (run_pandoc)
            cleaned_html = post_process_c_html(html_content)
            
            with open(output_html_path, 'w', encoding='utf-8') as f:
                f.write(cleaned_html)
        
        # Insert JavaScript for code blocks
        insert_javascript_in_html(output_html_path)
        
        return True
    
    except Exception as e:
        print(f"  Error processing {file_path}: {e}")
        return False

def _md_text(value: str) -> str:
    """Render a repository string as literal Markdown text (no HTML, no emphasis)."""
    return re.sub(r'([\\`*_\[\]<>!])', r'\\\1', escape_html(value))


def _md_url(path: str) -> str:
    """Percent-encode a repository path for use as a Markdown link target."""
    return url_quote(path, safe='/.-_~')


def convert_directory_tree_to_html(readme_content: str) -> str:
    """
    Converts a plain text directory tree block in README content into an HTML-formatted site map.
    
    The function searches for a code block representing a directory tree (using ASCII tree characters) in the README content, parses its structure, and replaces it with an HTML div containing a formatted list of directories and files. Directory and file names are converted into Markdown links pointing to their respective documentation pages, and descriptions are preserved if present.
    
    Args:
        readme_content: The content of the README file as a string.
    
    Returns:
        The modified README content with the directory tree replaced by an HTML site map.
    """
    tree_pattern = r'```\s*\n(├.*?\n.*?└.*?)\n```'
    tree_match = re.search(tree_pattern, readme_content, re.DOTALL)
    
    if not tree_match:
        return readme_content
        
    tree_text = tree_match.group(1)
    
    html_structure = ['<div class="repository-structure">']
    
    path_stack = []
    prev_indent = -1
    
    for line in tree_text.split('\n'):
        if not line.strip():
            continue
            
        indent_level = 0
        
        if '│   ' in line:
            indent_level = line.count('│   ')
        elif '    ' in line and ('├── ' in line or '└── ' in line):
            spaces_before_item = len(line) - len(line.lstrip(' '))
            indent_level = spaces_before_item // 4
        
        clean_line = line.replace('├── ', '').replace('└── ', '').replace('│   ', '')
        
        parts = clean_line.strip().split(None, 1)
        path = parts[0]
        description = parts[1] if len(parts) > 1 else ''
        
        is_dir = path.endswith('/')
        # Tree entries are plain text: escape names and descriptions so the
        # README cannot inject markup through the site map.
        safe_path = _md_text(path)
        safe_description = escape_html(description)
        
        if indent_level > prev_indent:
            if path_stack and prev_indent >= 0:
                path_stack.append(path_stack[-1])
        elif indent_level < prev_indent:
            for _ in range(prev_indent - indent_level):
                if path_stack:
                    path_stack.pop()
        
        indent = '  ' * indent_level
        
        item_html = f"{indent}* "
        
        if is_dir:
            dir_name = path.rstrip('/')
            # Build full directory path
            parent_path = path_stack[indent_level-1] if indent_level > 0 and path_stack else ""
            full_dir_path = f"{parent_path}/{dir_name}" if parent_path else dir_name
            full_dir_path = full_dir_path.lstrip('/')
            
            if full_dir_path == "basilisk/src" or full_dir_path.startswith("basilisk/src/"):
                # For basilisk/src directories, link to basilisk.fr or just show as text
                if full_dir_path == "basilisk/src":
                    item_html += f"**[{safe_path}](https://basilisk.fr/src/)** - {safe_description}"
                else:
                    # Subdirectories under basilisk/src
                    basilisk_subpath = full_dir_path.replace('basilisk/src/', '')
                    item_html += f"**[{safe_path}](https://basilisk.fr/src/{_md_url(basilisk_subpath)})** - {safe_description}"
            else:
                item_html += f"**[{safe_path}]({_md_url(dir_name)})** - {safe_description}"
            
            if len(path_stack) <= indent_level:
                path_stack.append(full_dir_path)
            else:
                path_stack[indent_level] = full_dir_path
        else:
            parent_path = path_stack[indent_level-1] if indent_level > 0 and path_stack else ""
            
            file_path = f"{parent_path}/{path}" if parent_path else path
            file_path = file_path.lstrip('/')
            
            # Check if this file is under basilisk/src
            if file_path.startswith('basilisk/src/'):
                # Link to external Basilisk documentation
                basilisk_path = file_path.replace('basilisk/src/', '')
                item_html += f"**[{safe_path}](https://basilisk.fr/src/{_md_url(basilisk_path)})** - {safe_description}"
            else:
                # Link to local documentation
                item_html += f"**[{safe_path}]({_md_url(file_path)}.html)** - {safe_description}"
        
        html_structure.append(item_html)
        prev_indent = indent_level
    
    html_structure.append('</div>')
    
    html_tree = '\n'.join(html_structure)
    modified_content = readme_content.replace(tree_match.group(0), html_tree)
    
    return modified_content

def generate_directory_index(directory_name: str, directory_path: Path, generated_files: Dict[Path, Path], docs_dir: Path, repo_root: Path) -> bool:
    """
    Generates an index.html page for a directory, listing all generated documentation files.
    
    Creates a directory index page that displays links to all HTML documentation files within the specified directory, including file descriptions extracted from meta tags. The output uses a template, formats the directory name for display, and includes file-type icons and descriptions. Returns True on success, or False if an error occurs.
    """
    try:
        index_path = directory_path / "index.html"
        
        # Filter files in this directory
        directory_files = {}
        for original_path, html_path in generated_files.items():
            if html_path.parent == directory_path and html_path.name != "index.html":
                relative_original_path = original_path.relative_to(repo_root)
                relative_html_path = html_path.relative_to(directory_path)
                directory_files[html_path] = {
                    "html_path": relative_html_path,
                    "original_path": relative_original_path,
                    "name": relative_original_path.name,
                    "description": "",
                }
                
        # Extract descriptions
        for html_path, info in directory_files.items():
            try:
                html_content = html_path.read_text(encoding='utf-8')
                desc_match = re.search(r'<meta\s+name="description"\s+content="([^"]+)"', html_content)
                if desc_match:
                    # Stored attribute-escaped; unescape here, escape on output.
                    description = html.unescape(desc_match.group(1)).strip()
                    if len(description) > 120:
                        description = description[:117] + "..."
                    info["description"] = description
            except Exception as e:
                print(f"Error extracting description from {html_path}: {e}")
        
        # Read template
        template_path = TEMPLATE_PATH
        try:
            with open(template_path, 'r', encoding='utf-8') as f:
                template_content = f.read()
        except Exception as e:
            print(f"Error reading template: {e}")
            return False
            
        # Format directory name for title
        formatted_dir_name = directory_name.capitalize()
        if formatted_dir_name == 'Src-local':
            formatted_dir_name = "Local Source Files"
        elif formatted_dir_name == 'Simulationcases':
            formatted_dir_name = "Simulation Cases"  
        elif formatted_dir_name == 'Postprocess':
            formatted_dir_name = "Post-Processing Tools"
            
        # Create TOC content
        toc_html = f"<h1>{escape_html(formatted_dir_name)}</h1>\n\n"
        
        if directory_files:
            toc_html += '<div class="documentation-section">\n'
            toc_html += '<table class="documentation-files">\n'
            
            # Sort files by name
            sorted_files = sorted(directory_files.values(), key=lambda x: x['original_path'].name.lower())
            
            for info in sorted_files:
                file_extension = info["original_path"].suffix.lower()
                file_type_class = "file-other"
                
                if file_extension in [".c", ".h"]:
                    file_type_class = "file-c"
                elif file_extension in [".py"]:
                    file_type_class = "file-python"
                elif file_extension in [".ipynb"]:
                    file_type_class = "file-jupyter"
                    
                file_name = escape_html(info["name"])
                file_href = escape_html(url_quote(info["html_path"].as_posix(), safe='/'))
                file_desc = escape_html(info["description"])

                toc_html += f'<tr>\n'
                toc_html += f'  <td class="file-icon"><span class="{file_type_class}"></span></td>\n'
                toc_html += f'  <td class="file-link" style="padding-right: 2em;"><a href="{file_href}" class="doc-link-button">{file_name}</a></td>\n'
                toc_html += f'  <td class="file-desc">{file_desc}</td>\n'
                toc_html += f'</tr>\n'
                
            toc_html += '</table>\n'
            toc_html += '</div>\n'
        else:
            toc_html += '<p>No documentation files found in this directory.</p>\n'
            
        # Replace template variables
        page_title = escape_html(f"{formatted_dir_name} | Documentation")
        html_content = template_content
        html_content = html_content.replace("$if(pagetitle)$$pagetitle$$endif$$if(wikititle)$ | $wikititle$$endif$", page_title)
        html_content = html_content.replace(
            "$if(description)$$description$$else$Computational fluid dynamics simulations using Basilisk C framework.$endif$", 
            "Documentation for the CoMPhy-Lab computational fluid dynamics framework."
        )
        html_content = html_content.replace(
            "$if(keywords)$$keywords$$else$fluid dynamics, CFD, Basilisk, multiphase flow, computational physics$endif$", 
            escape_html(f"fluid dynamics, CFD, Basilisk, {directory_name}, documentation")
        )
        html_content = html_content.replace("$if(reponame)$$reponame$$else$Documentation$endif$", escape_html(REPO_NAME))
        
        # Replace asset prefix based on depth
        asset_path_prefix = calculate_asset_prefix(index_path, docs_dir)
        html_content = html_content.replace("$asset_path_prefix$", asset_path_prefix)

        # Replace GitHub organization and repository variables
        # Checkout/remote-derived values: escape like every other -V value.
        html_content = html_content.replace("$github_org$", escape_html(GITHUB_ORG))
        html_content = html_content.replace("$github_repo$", escape_html(GITHUB_REPO))
        html_content = html_content.replace("$base_domain$", escape_html(BASE_DOMAIN))
        html_content = html_content.replace("$reponame$", escape_html(REPO_NAME))

        # Handle source_path conditionals - directory index pages have no source file
        # Replace specific known patterns to avoid regex issues with nested variables
        # 1. The href edit path: $if(source_path)$/edit/main/$source_path$$endif$ -> empty
        html_content = html_content.replace('$if(source_path)$/edit/main/$source_path$$endif$', '')
        # 2. The link text with else: keep "View repository"
        html_content = html_content.replace('$if(source_path)$Edit this page$else$View repository$endif$', 'View repository')

        # Handle conditional blocks
        if "$if(tabs)$" in html_content:
            html_content = re.sub(r'\$if\(tabs\)\$(.*?)\$tabs\$(.*?)\$endif\$', '', html_content, flags=re.DOTALL)
        
        # Replace main content
        content_replacement = toc_html
        html_content = re.sub(
            r'<div class="page-content">\s*.*?\$body\$.*?</div>', 
            f'<div class="page-content">\n{content_replacement}\n</div>', 
            html_content, flags=re.DOTALL
        )
        
        # Remove remaining template variables
        html_content = re.sub(r'\$[a-zA-Z0-9_]+\$', '', html_content)
        html_content = re.sub(r'\$if\([^)]+\)\$.*?\$endif\$', '', html_content, flags=re.DOTALL)
        
        # Clean up any dynamic path scripts
        html_content = re.sub(r'<script[^>]*>\s*// Dynamic base path resolution.*?</script>', '', html_content, flags=re.DOTALL)
        html_content = re.sub(r'<script[^>]*>\s*// Helper function to create dynamic asset paths.*?</script>', '', html_content, flags=re.DOTALL)
        html_content = re.sub(r'<script[^>]*>\s*window\.basePath\s*=.*?</script>', '', html_content, flags=re.DOTALL)
        html_content = re.sub(r'<script[^>]*>\s*function\s+assetPath.*?</script>', '', html_content, flags=re.DOTALL)

        # Write the HTML file
        index_path.write_text(html_content, encoding='utf-8')
        print(f"Generated index page for directory: {directory_name}")
        return True
        
    except Exception as e:
        print(f"Error generating directory index for {directory_name}: {e}")
        import traceback
        traceback.print_exc()
        return False

def get_title_from_filename(filename: str) -> str:
    """
    Converts a filename into a human-readable title.
    
    Removes the file extension, replaces dashes and underscores with spaces, and capitalizes each word.
    """
    name = filename.split('.')[0]
    name = name.replace('-', ' ').replace('_', ' ')
    return ' '.join(word.capitalize() for word in name.split())

def generate_index(readme_path: Path, index_path: Path, generated_files: Dict[Path, Path], 
                  docs_dir: Path, repo_root: Path) -> bool:
    """
                  Generates the main index.html page from README.md, appending grouped documentation links.
                  
                  Reads the README.md file, converts any directory tree blocks to HTML, and appends a section listing links to all generated documentation files, grouped by top-level directory. Converts the combined content to HTML using Pandoc with the project template, post-processes code blocks, and injects JavaScript for enhanced code block interaction.
                  
                  Args:
                      readme_path: Path to the README.md file.
                      index_path: Output path for the generated index.html.
                      generated_files: Mapping of source file paths to their corresponding generated HTML paths.
                      docs_dir: Path to the documentation output directory.
                      repo_root: Path to the repository root.
                  
                  Returns:
                      True if index.html was generated successfully, False otherwise.
                  """
    if not readme_path.exists():
        print(f"Warning: README.md not found at {readme_path}")
        readme_content = "# Project Documentation\n"
    else:
        readme_content = readme_path.read_text(encoding='utf-8')
        
    # Convert directory tree to HTML
    readme_content = convert_directory_tree_to_html(readme_content)

    # Add documentation links section
    links_markdown = "\n\n## Generated Documentation\n\n"
    
    # Group links by top-level directory
    grouped_links = {}
    for original_path, html_path in generated_files.items():
        relative_html_path = html_path.relative_to(docs_dir)
        relative_original_path = original_path.relative_to(repo_root)
        
        top_dir = "root" if len(relative_original_path.parts) == 1 else relative_original_path.parts[0]
            
        if top_dir not in grouped_links:
            grouped_links[top_dir] = []
        
        grouped_links[top_dir].append(
            f"- [{_md_text(relative_original_path.as_posix())}]({_md_url(relative_html_path.as_posix())})"
        )

    # Add root directory section
    if 'root' in grouped_links and grouped_links['root']:
        links_markdown += f"### Root Directory\n\n"
        links_markdown += "\n".join(sorted(grouped_links['root']))
        links_markdown += "\n\n"
    
    # Add sections for source directories
    for top_dir in sorted(grouped_links.keys()):
        if top_dir in SOURCE_DIRS:
            links_markdown += f"### {top_dir}\n\n"
            links_markdown += "\n".join(sorted(grouped_links[top_dir]))
            links_markdown += "\n\n"

    # Append links to the end
    final_readme_content = readme_content + links_markdown

    # Convert to HTML for index.html
    print(f"Generating index.html with REPO_NAME={REPO_NAME}")
    
    # Use "." as asset path prefix for main index
    asset_path_prefix = "."
    
    body_html = pandoc_fragment(final_readme_content, PANDOC_INDEX_FORMAT,
                                body_transform=transform_python_shell_body)
    if body_html is None:
        print("Error generating index.html: Pandoc failed")
        return False

    variables = {
        'wikititle': WIKI_TITLE,
        'reponame': REPO_NAME,
        'github_org': GITHUB_ORG,
        'github_repo': GITHUB_REPO,
        'base_domain': BASE_DOMAIN,
        'base': '/',
        'notitle': 'true',
        'pagetitle': WIKI_TITLE,
        'asset_path_prefix': asset_path_prefix,
    }
    debug_print(f"  [Debug Index] Target path: {index_path}")
    if not render_page(body_html, index_path, TEMPLATE_PATH, variables):
        print("Error generating index.html")
        return False

    # Post-process index.html for code blocks
    try:
        with open(index_path, 'r', encoding='utf-8') as f_in:
            index_html_content = f_in.read()
        
        processed_html = post_process_python_shell_html(index_html_content)
        
        with open(index_path, 'w', encoding='utf-8') as f_out:
            f_out.write(processed_html)
            
    except Exception as e:
        print(f"Warning: Failed to process code blocks in {index_path}: {e}")

    # Insert JavaScript
    insert_javascript_in_html(index_path)
    
    return True

def generate_robots_txt(docs_dir: Path) -> bool:
    """
    Creates a robots.txt file in the documentation directory to allow all user agents and specify the sitemap location.
    
    Args:
        docs_dir: Path to the documentation output directory.
    
    Returns:
        True if the robots.txt file was generated successfully, False otherwise.
    """
    robots_path = docs_dir / 'robots.txt'
    
    try:
        with open(robots_path, 'w', encoding='utf-8') as f:
            f.write('User-agent: *\n')
            f.write('Allow: /\n\n')
            f.write(f'Sitemap: {BASE_DOMAIN}/sitemap.xml\n')
        
        debug_print(f"Generated robots.txt at {robots_path}")
        return True
        
    except Exception as e:
        print(f"Error generating robots.txt: {e}")
        return False

def generate_sitemap(docs_dir: Path, generated_files: Dict[Path, Path]) -> bool:
    """
    Generates a sitemap.xml file listing all generated HTML documentation pages for search engines.
    
    The sitemap includes the homepage and all generated HTML files, assigning higher priority to index pages and files in key directories. Returns True if the sitemap is created successfully, otherwise False.
    """
    sitemap_path = docs_dir / 'sitemap.xml'
    
    try:
        with open(sitemap_path, 'w', encoding='utf-8') as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            f.write('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n')
            
            # Add homepage
            f.write('  <url>\n')
            f.write(f'    <loc>{BASE_DOMAIN}/</loc>\n')
            f.write('    <changefreq>weekly</changefreq>\n')
            f.write('    <priority>1.0</priority>\n')
            f.write('  </url>\n')
            
            # Add all HTML files
            for _, html_path in generated_files.items():
                relative_path = html_path.relative_to(docs_dir)
                url_path = str(relative_path).replace('\\', '/')
                
                f.write('  <url>\n')
                f.write(f'    <loc>{escape_html(BASE_DOMAIN + "/" + url_quote(url_path, safe="/"))}</loc>\n')
                f.write('    <changefreq>monthly</changefreq>\n')
                
                # Higher priority for important files
                if 'index' in url_path or url_path.startswith('src-local/'):
                    f.write('    <priority>0.8</priority>\n')
                else:
                    f.write('    <priority>0.6</priority>\n')
                    
                f.write('  </url>\n')
            
            f.write('</urlset>\n')
        
        debug_print(f"Generated sitemap at {sitemap_path}")
        return True
        
    except Exception as e:
        print(f"Error generating sitemap: {e}")
        return False

def copy_css_file(css_path: Path, docs_dir: Path) -> bool:
    """
    Copies a CSS file to the documentation directory.
    
    Args:
    	css_path: Path to the source CSS file.
    	docs_dir: Path to the documentation output directory.
    
    Returns:
    	True if the file was copied successfully, False otherwise.
    """
    try:
        shutil.copy2(css_path, docs_dir / css_path.name)
        debug_print(f"Copied CSS file to {docs_dir / css_path.name}")
        return True
    except Exception as e:
        print(f"Error copying CSS file: {e}")
        return False

def create_favicon_files(docs_dir: Path, logos_dir: Path) -> bool:
    """
    Creates favicon files and a web manifest in the documentation assets directory.
    
    Copies existing favicon files from the source favicon directory to `docs/assets/favicon`. If a logo file is found in the logos directory, generates a `site.webmanifest` file if it does not already exist.
    
    Args:
        docs_dir: Path to the documentation output directory.
        logos_dir: Path to the directory containing logo files.
    
    Returns:
        True if favicon files and manifest are created successfully, False otherwise.
    """
    try:
        favicon_dir = docs_dir / "assets" / "favicon"
        favicon_dir.mkdir(exist_ok=True)
        
        # Copy existing favicon files if available
        source_favicon_dir = Path(logos_dir.parent, "favicon")
        if source_favicon_dir.exists() and source_favicon_dir.is_dir():
            for item in source_favicon_dir.glob('*'):
                if item.is_file():
                    shutil.copy2(item, favicon_dir / item.name)
                    debug_print(f"Copied favicon file: {item.name}")
        
        # Find logo file
        logo_file = None
        for logo_name in ["CoMPhy-Lab.svg", "CoMPhy-Lab-no-name.png", "logoBasilisk_TransparentBackground.png"]:
            if (logos_dir / logo_name).exists():
                logo_file = logos_dir / logo_name
                break
        
        if logo_file:
            # Create webmanifest if missing
            webmanifest_path = favicon_dir / "site.webmanifest"
            if not webmanifest_path.exists():
                with open(webmanifest_path, 'w', encoding='utf-8') as f:
                    f.write('''{
  "name": "CoMPhy Lab",
  "short_name": "CoMPhy",
  "icons": [
    {
      "src": "favicon-96x96.png",
      "sizes": "96x96",
      "type": "image/png"
    },
    {
      "src": "favicon.svg",
      "sizes": "any",
      "type": "image/svg+xml"
    },
    {
      "src": "favicon.ico",
      "sizes": "48x48",
      "type": "image/x-icon"
    }
  ],
  "theme_color": "#ffffff",
  "background_color": "#ffffff",
  "display": "standalone",
  "start_url": "../..",
  "scope": "../.."
}''')
                debug_print(f"Created site.webmanifest")
        
        return True
    except Exception as e:
        print(f"Error creating favicon files: {e}")
        return False

def copy_assets(assets_dir: Path, docs_dir: Path) -> bool:
    """
    Copies all asset files (CSS, JavaScript, images, logos, and favicons) from the source assets directory to the documentation output directory, migrating legacy files and ensuring required assets are present.
    
    Returns:
        True if all assets are copied successfully, False if any error occurs.
    """
    try:
        debug_print(f"Copying assets from {assets_dir} to {docs_dir}")
        
        # Create assets directory
        docs_assets_dir = docs_dir / "assets"
        docs_assets_dir.mkdir(exist_ok=True)
        
        # Copy CSS files
        css_dir = assets_dir / "css"
        docs_css_dir = docs_assets_dir / "css"
        docs_css_dir.mkdir(exist_ok=True, parents=True)
        
        if css_dir.exists():
            for css_file in css_dir.glob("**/*"):
                if css_file.is_file():
                    rel_path = css_file.relative_to(css_dir)
                    dest_path = docs_css_dir / rel_path
                    dest_path.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copy2(css_file, dest_path)
                    debug_print(f"Copied {css_file} to {dest_path}")
        
        # Copy JS files
        js_dir = assets_dir / "js"
        docs_assets_js_dir = docs_assets_dir / "js"
        docs_assets_js_dir.mkdir(exist_ok=True, parents=True)

        if js_dir.exists():
            for js_file in js_dir.glob("**/*"):
                if js_file.is_file():
                    rel_path = js_file.relative_to(js_dir)
                    dest_path = docs_assets_js_dir / rel_path
                    dest_path.parent.mkdir(exist_ok=True, parents=True)
                    try:
                        shutil.copy2(js_file, dest_path)
                        debug_print(f"Copied {js_file} to {dest_path}")
                    except Exception as e:
                        print(f"Error copying JS file {js_file}: {e}")

        # Handle legacy JS files
        legacy_js_dir = docs_dir / "js"
        if legacy_js_dir.exists() and legacy_js_dir.is_dir():
            for legacy_file in legacy_js_dir.glob("*"):
                if legacy_file.is_file():
                    try:
                        shutil.copy2(legacy_file, docs_assets_js_dir / legacy_file.name)
                        debug_print(f"Migrated legacy JS file {legacy_file}")
                    except Exception as e:
                        print(f"Error migrating legacy JS file {legacy_file}: {e}")
            try:
                for legacy_file in legacy_js_dir.glob("*"):
                    legacy_file.unlink()
                legacy_js_dir.rmdir()
                debug_print("Removed legacy docs/js directory.")
            except Exception as e:
                print(f"Error removing legacy docs/js directory: {e}")

        # Ensure required JS files
        required_js = ["search_db.json", "command-palette.js", "command-data.js"]
        for req_file in required_js:
            src_file = js_dir / req_file
            dest_file = docs_assets_js_dir / req_file
            if not dest_file.exists() and src_file.exists():
                try:
                    shutil.copy2(src_file, dest_file)
                    debug_print(f"Copied required JS file {src_file}")
                except Exception as e:
                    print(f"Error copying required JS file {src_file}: {e}")

        # Copy images
        img_dir = assets_dir / "images"
        docs_img_dir = docs_assets_dir / "images"
        
        if img_dir.exists():
            docs_img_dir.mkdir(exist_ok=True, parents=True)
            for img_file in img_dir.glob("**/*"):
                if img_file.is_file():
                    rel_path = img_file.relative_to(img_dir)
                    dest_path = docs_img_dir / rel_path
                    dest_path.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copy2(img_file, dest_path)
                    debug_print(f"Copied {img_file} to {dest_path}")
                    
        # Copy logos
        logos_dir = assets_dir / "logos"
        docs_logos_dir = docs_assets_dir / "logos"
        
        if logos_dir.exists():
            docs_logos_dir.mkdir(exist_ok=True, parents=True)
            for logo_file in logos_dir.glob("**/*"):
                if logo_file.is_file():
                    rel_path = logo_file.relative_to(logos_dir)
                    dest_path = docs_logos_dir / rel_path
                    dest_path.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copy2(logo_file, dest_path)
                    debug_print(f"Copied {logo_file} to {dest_path}")
        
        # NOTE: custom_styles.css is already copied to docs/assets/css/ above
        # No need to copy it to root since all HTML files reference assets/css/custom_styles.css
        
        # Create favicon files
        logos_dir = assets_dir / "logos"
        if logos_dir.exists():
            create_favicon_files(docs_dir, logos_dir)

        # Copy favicon files to root
        favicon_source_dir = assets_dir / "favicon"
        if favicon_source_dir.exists() and favicon_source_dir.is_dir():
            for fav_file in favicon_source_dir.glob("*"):
                if fav_file.is_file():
                    shutil.copy2(fav_file, docs_dir / fav_file.name)
                    debug_print(f"Copied {fav_file.name} to root")

        # Copy Basilisk JS files
        static_js_dir = DARCSIT_DIR / "static" / "js"
        docs_assets_js_dir = docs_dir / "assets" / "js"
        docs_assets_js_dir.mkdir(exist_ok=True, parents=True)
        if static_js_dir.exists() and static_js_dir.is_dir():
            for js_file in static_js_dir.glob("*.js"):
                try:
                    shutil.copy2(js_file, docs_assets_js_dir / js_file.name)
                    debug_print(f"Copied Basilisk JS file: {js_file.name}")
                except Exception as e:
                    print(f"Error copying Basilisk JS file {js_file}: {e}")

        # Copy Basilisk images
        static_img_dir = DARCSIT_DIR / "static" / "img"
        docs_assets_img_dir = docs_dir / "assets" / "img"
        if static_img_dir.exists() and static_img_dir.is_dir():
            docs_assets_img_dir.mkdir(exist_ok=True, parents=True)
            for img_file in static_img_dir.glob("**/*"):
                if img_file.is_file():
                    rel_path = img_file.relative_to(static_img_dir)
                    dest_path = docs_assets_img_dir / rel_path
                    dest_path.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copy2(img_file, dest_path)
                    debug_print(f"Copied Basilisk image: {img_file}")

        # Patch Basilisk JS for project pages
        patch_basilisk_js_assets(docs_assets_js_dir)

        return True
    except Exception as e:
        print(f"Error copying assets: {e}")
        return False

def patch_basilisk_js_assets(docs_assets_js_dir: Path) -> None:
    patches = {
        "plots.js": [
            (r"(?m)^(\s*)id\s*=", r"\1const id =")
        ],
        "status.js": [
            (r"(?m)^(\s*)remaining\s*=", r"\1let remaining =")
        ],
        "preview.js": [
            (r"(?m)^(\s*)checked\s*=", r"\1let checked ="),
            (r"(?m)^(\s*)remaining\s*=", r"\1let remaining =")
        ]
    }

    for filename, replacements in patches.items():
        file_path = docs_assets_js_dir / filename
        if not file_path.exists():
            continue
        try:
            content = file_path.read_text(encoding='utf-8')
        except Exception as e:
            print(f"Warning: Could not read {file_path}: {e}")
            continue

        updated = content
        for pattern, replacement in replacements:
            updated = re.sub(pattern, replacement, updated)

        if updated != content:
            try:
                file_path.write_text(updated, encoding='utf-8')
                debug_print(f"Patched Basilisk JS file: {filename}")
            except Exception as e:
                print(f"Warning: Could not write {file_path}: {e}")

def main():
    """
    Generates the complete HTML documentation site for the project.
    
    Creates the documentation output directory, optionally cleans existing HTML files if force rebuild is enabled, copies all required assets, processes each supported source file into HTML with appropriate post-processing, generates index pages for directories and the main index from README.md, and creates robots.txt and sitemap.xml for search engines. Also copies additional JavaScript files required for Basilisk integration and cleans up temporary files.
    """
    if not validate_config():
        return 1
    
    try:
        # Create docs directory
        DOCS_DIR.mkdir(exist_ok=True)
        
        force_rebuild = FORCE_REBUILD
        if not force_rebuild and not sanitised_output_trusted():
            print("\nExisting docs were not built by this sanitising generator "
                  f"(no {SANITISER_STAMP.name} v{SANITISER_VERSION}); forcing a clean rebuild.")
            force_rebuild = True

        # Clean docs if force-rebuild enabled
        if force_rebuild:
            SANITISER_STAMP.unlink(missing_ok=True)
            print("\nForce rebuild enabled. Cleaning docs directory...")
            cleanup_failures = 0
            for html_file in DOCS_DIR.rglob('*.html'):
                try:
                    html_file.unlink()
                    debug_print(f"Removed {html_file}")
                except Exception as e:
                    cleanup_failures += 1
                    print(f"Error: Could not remove {html_file}: {e}")
            if cleanup_failures:
                # A page that survives the clean may be pre-sanitiser output;
                # never stamp (or publish) a tree that still contains it.
                print(f"Error: {cleanup_failures} existing page(s) could not be removed; "
                      "fix permissions and rebuild. Docs left unstamped.")
                raise SystemExit(1)
        
        # Copy assets
        print("\nCopying assets...")
        assets_dir = REPO_ROOT / '.github' / 'assets'
        if not copy_assets(assets_dir, DOCS_DIR):
            print("Failed to copy assets.")
            return 1
        
        # Find source files
        source_files = find_source_files(REPO_ROOT, SOURCE_DIRS)
        if not source_files:
            print("No source files found.")
            return 1
        
        # Dictionary for generated files
        generated_files = {}
        
        # Process each file
        for file_path in source_files:
            # Create output path
            relative_path = file_path.relative_to(REPO_ROOT)
            output_html_path = DOCS_DIR / relative_path.with_suffix(relative_path.suffix + '.html')
            
            # Create output directory
            output_html_path.parent.mkdir(parents=True, exist_ok=True)
            
            # Skip if not forced and file exists
            if not force_rebuild and output_html_path.exists() and \
                    SANITISED_PAGE_MARKER in output_html_path.read_text(encoding='utf-8', errors='replace'):
                print(f"  Skipping existing file: {output_html_path.relative_to(DOCS_DIR)}")
                generated_files[file_path] = output_html_path
                continue
            
            # Process file
            if process_file_with_page2html_logic(
                file_path, 
                output_html_path, 
                REPO_ROOT, 
                BASILISK_DIR, 
                DARCSIT_DIR, 
                TEMPLATE_PATH, 
                BASE_URL, 
                WIKI_TITLE, 
                LITERATE_C_SCRIPT,
                DOCS_DIR
            ):
                generated_files[file_path] = output_html_path
        
        # Generate folder index pages
        print("\nGenerating folder index pages...")
        for source_dir in SOURCE_DIRS:
            docs_source_dir = DOCS_DIR / source_dir
            if docs_source_dir.exists():
                if not generate_directory_index(source_dir, docs_source_dir, generated_files, DOCS_DIR, REPO_ROOT):
                    print(f"Failed to generate index for {source_dir}.")
        
        # Generate main index.html
        print("\nGenerating main index.html...")
        if not generate_index(README_PATH, INDEX_PATH, generated_files, DOCS_DIR, REPO_ROOT):
            print("Failed to generate index.html.")
            return 1
        
        # Generate robots.txt and sitemap
        print("\nGenerating robots.txt...")
        generate_robots_txt(DOCS_DIR)
        
        print("\nGenerating sitemap...")
        generate_sitemap(DOCS_DIR, generated_files)
        
        SANITISER_STAMP.write_text(SANITISER_VERSION + "\n", encoding='utf-8')
        # Completion token for build.sh: written only after the stamp, i.e. after a
        # complete build, and unique to this invocation.
        _completion_file = os.environ.get('COMPHY_DOCS_COMPLETION_FILE')
        if _completion_file:
            Path(_completion_file).write_text(
                os.environ.get('COMPHY_DOCS_COMPLETION_TOKEN', ''), encoding='utf-8')
        print("\nDocumentation generation complete.")
        print(f"Output generated in: {DOCS_DIR}")

        # Copy Basilisk JS to assets
        js_src_dir = BASILISK_DIR / 'src' / 'darcsit' / 'static' / 'js'
        js_dest_dir = DOCS_DIR / 'assets' / 'js'
        js_dest_dir.mkdir(parents=True, exist_ok=True)
        for js_file in ['jquery.min.js', 'jquery-ui.packed.js', 'plots.js']:
            src = js_src_dir / js_file
            dst = js_dest_dir / js_file
            if src.exists():
                shutil.copy2(src, dst)
                print(f"Copied Basilisk JS file {src} to {dst}")
            else:
                print(f"Warning: Basilisk JS file {src} not found")
        
    finally:
        # Clean up temporary template
        temp_template_path = TEMPLATE_PATH.parent / (TEMPLATE_PATH.stem.replace('.temp', '') + '.temp.html')
        if temp_template_path.exists():
            try:
                temp_template_path.unlink()
                debug_print(f"Cleaned up temporary template file")
            except Exception as e:
                print(f"Warning: Could not delete temporary template file: {e}")

if __name__ == "__main__":
    # Non-zero when the build gave up, so build.sh can fail closed.
    raise SystemExit(main())
