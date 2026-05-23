"""
Coder Buddy - Self-Healing Execution Sandbox
===============================================
Runs generated code in an isolated temporary environment,
captures errors, and provides tracebacks for the Coder agent
to auto-fix in a self-healing loop.
"""

import os
import sys
import subprocess
import tempfile
import shutil
from pathlib import Path
from typing import Optional


# Maximum execution time (seconds)
SANDBOX_TIMEOUT = 30

# Maximum output capture (characters)
MAX_OUTPUT = 5000

# File extensions that can be executed
EXECUTABLE_EXTENSIONS = {
    ".py": "python",
    ".js": "node",
    ".ts": "npx ts-node",
    ".sh": "bash",
}


class SandboxResult:
    """Result of running code in the sandbox."""

    def __init__(
        self,
        success: bool,
        stdout: str = "",
        stderr: str = "",
        return_code: int = 0,
        error_summary: str = "",
        files_tested: list[str] = None,
    ):
        self.success = success
        self.stdout = stdout
        self.stderr = stderr
        self.return_code = return_code
        self.error_summary = error_summary
        self.files_tested = files_tested or []

    def to_report(self) -> str:
        """Generate a human-readable report."""
        status = "PASS" if self.success else "FAIL"
        icon = "✅" if self.success else "❌"

        report_parts = [
            f"## {icon} Sandbox Execution: {status}\n",
            f"**Files tested**: {', '.join(self.files_tested) or 'None'}\n",
            f"**Return code**: {self.return_code}\n",
        ]

        if self.stdout:
            report_parts.append(
                f"\n### 📤 Standard Output\n```\n{self.stdout[:MAX_OUTPUT]}\n```\n"
            )

        if self.stderr:
            report_parts.append(
                f"\n### ⚠️ Standard Error\n```\n{self.stderr[:MAX_OUTPUT]}\n```\n"
            )

        if self.error_summary:
            report_parts.append(
                f"\n### 🔍 Error Analysis\n{self.error_summary}\n"
            )

        return "\n".join(report_parts)

    def to_fix_prompt(self) -> str:
        """Generate a prompt for the Coder agent to fix the errors."""
        if self.success:
            return ""

        return (
            f"## ❌ SANDBOX EXECUTION FAILED — AUTO-FIX REQUIRED\n\n"
            f"The code was executed in a sandbox and produced errors.\n"
            f"You MUST fix these errors and regenerate the code.\n\n"
            f"### Error Output (stderr):\n"
            f"```\n{self.stderr[:3000]}\n```\n\n"
            f"### Standard Output (stdout):\n"
            f"```\n{self.stdout[:1000]}\n```\n\n"
            f"### Files that were tested:\n"
            f"{chr(10).join(f'- `{f}`' for f in self.files_tested)}\n\n"
            f"Fix ALL errors. The code must run without any tracebacks or exceptions.\n"
        )


def run_in_sandbox(
    generated_files: dict[str, str],
    entry_point: Optional[str] = None,
) -> SandboxResult:
    """
    Run generated code in a temporary sandbox directory.

    Parameters
    ----------
    generated_files : dict[str, str]
        Mapping of file paths to their content.
    entry_point : str, optional
        Specific file to execute. If None, auto-detects the entry point.

    Returns
    -------
    SandboxResult
        Result of the execution with stdout, stderr, and status.
    """
    if not generated_files:
        return SandboxResult(
            success=False,
            error_summary="No files to execute.",
        )

    # Create temporary directory
    sandbox_dir = tempfile.mkdtemp(prefix="coderbuddy_sandbox_")

    try:
        # Write all generated files to the sandbox
        for filepath, content in generated_files.items():
            # Sanitize path
            clean_path = filepath.lstrip("/").lstrip("\\")
            if ".." in clean_path:
                continue

            full_path = Path(sandbox_dir) / clean_path
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(content, encoding="utf-8")

        # Find the entry point file
        if entry_point is None:
            entry_point = _find_entry_point(generated_files)

        if entry_point is None:
            return SandboxResult(
                success=True,
                error_summary="No executable entry point found (no .py/.js files). Skipping execution.",
                files_tested=[],
            )

        # Determine the executor
        ext = Path(entry_point).suffix.lower()
        executor = EXECUTABLE_EXTENSIONS.get(ext)

        if executor is None:
            return SandboxResult(
                success=True,
                error_summary=f"No executor for {ext} files. Skipping.",
                files_tested=[entry_point],
            )

        # Run the code
        entry_path = Path(sandbox_dir) / entry_point
        cmd = f"{executor} \"{entry_path}\""
        
        is_streamlit = False
        if ext == ".py":
            try:
                content = entry_path.read_text(encoding="utf-8")
                if "import streamlit" in content or "from streamlit " in content or "from streamlit\n" in content:
                    is_streamlit = True
                    import random
                    rand_port = random.randint(10000, 65000)
                    cmd = f"\"{sys.executable}\" -m streamlit run \"{entry_path}\" --server.headless=true --server.port={rand_port}"
            except Exception:
                pass

        # Check if requirements.txt exists and install deps
        req_path = Path(sandbox_dir) / "requirements.txt"
        if req_path.exists() and ext == ".py":
            _install_requirements(sandbox_dir, req_path)

        # Setup PYTHONPATH so Python can find modules in sandbox root and installed _libs
        current_pythonpath = os.environ.get("PYTHONPATH", "")
        paths_to_add = [
            str(Path(sandbox_dir).absolute()),
            str((Path(sandbox_dir) / "_libs").absolute())
        ]
        if current_pythonpath:
            paths_to_add.append(current_pythonpath)
        new_pythonpath = os.pathsep.join(paths_to_add)

        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": new_pythonpath
        }

        run_timeout = 15 if is_streamlit else SANDBOX_TIMEOUT

        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=run_timeout,
            cwd=sandbox_dir,
            env=env,
        )

        success = result.returncode == 0
        error_summary = ""

        # Some environment executions (like Node async unhandled) might return 0 but print errors.
        if success and result.stderr and ("ReferenceError:" in result.stderr or "Traceback (most recent call last):" in result.stderr):
            success = False

        if not success:
            error_summary = _analyze_error(result.stderr, entry_point)

        return SandboxResult(
            success=success,
            stdout=result.stdout[:MAX_OUTPUT],
            stderr=result.stderr[:MAX_OUTPUT],
            return_code=result.returncode,
            error_summary=error_summary,
            files_tested=[entry_point],
        )

    except subprocess.TimeoutExpired as e:
        stdout = e.stdout if isinstance(e.stdout, str) else (e.stdout.decode('utf-8', errors='ignore') if e.stdout else "")
        stderr = e.stderr if isinstance(e.stderr, str) else (e.stderr.decode('utf-8', errors='ignore') if e.stderr else "")
        
        is_server = False
        try:
            ep = Path(sandbox_dir) / (entry_point or "")
            if ep.exists() and ep.suffix.lower() == ".py":
                content = ep.read_text(encoding="utf-8")
                if "import streamlit" in content or "from streamlit" in content or "fastapi" in content.lower() or "flask" in content.lower() or "uvicorn" in content.lower():
                    is_server = True
        except Exception:
            pass

        has_error = False
        error_indicators = ["Traceback (most", "SyntaxError:", "No module named", "IndentationError:"]
        if any(ind in stderr for ind in error_indicators) or any(ind in stdout for ind in error_indicators):
            has_error = True

        if is_server and not has_error:
            return SandboxResult(
                success=True,
                stdout=stdout[:MAX_OUTPUT],
                stderr=stderr[:MAX_OUTPUT],
                return_code=0,
                error_summary="Web server started successfully (timed out as expected).",
                files_tested=[entry_point] if entry_point else [],
            )

        err_msg = stderr if stderr else stdout
        timeout_val = locals().get("run_timeout", SANDBOX_TIMEOUT)
        return SandboxResult(
            success=False,
            stderr=f"Execution timed out after {timeout_val} seconds.\n\nPartial output:\n{err_msg[:1000]}",
            error_summary="The code took too long to execute. Check for infinite loops.",
            files_tested=[entry_point] if entry_point else [],
        )
    except Exception as e:
        return SandboxResult(
            success=False,
            stderr=str(e),
            error_summary=f"Sandbox error: {str(e)}",
            files_tested=[entry_point] if entry_point else [],
        )
    finally:
        # Clean up sandbox directory
        try:
            shutil.rmtree(sandbox_dir, ignore_errors=True)
        except Exception:
            pass


def _find_entry_point(files: dict[str, str]) -> Optional[str]:
    """
    Auto-detect the entry point file to execute.

    Priority order:
    1. main.py / app.py / index.py / run.py
    2. Any file with `if __name__` guard
    3. Any .py file
    4. index.js / main.js / app.js
    """
    is_frontend = any(f.endswith(".html") for f in files)

    # Priority filenames
    priority_names = [
        "main.py", "app.py", "index.py", "run.py",
    ]
    if not is_frontend:
        priority_names.extend(["main.js", "index.js", "app.js"])

    # Check priority names (handle nested paths)
    for priority in priority_names:
        for filepath in files:
            if filepath.endswith(priority):
                return filepath

    # Check for __name__ == "__main__" guard
    for filepath, content in files.items():
        if filepath.endswith(".py") and '__name__' in content and '__main__' in content:
            return filepath

    # Fall back to first .py file
    for filepath in files:
        if filepath.endswith(".py"):
            return filepath

    # Fall back to first .js file (only if not frontend)
    if not is_frontend:
        for filepath in files:
            if filepath.endswith(".js"):
                return filepath

    return None


def _install_requirements(sandbox_dir: str, req_path: Path) -> None:
    """Attempt to install requirements in the sandbox (best effort)."""
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(req_path),
             "--quiet", "--target", str(Path(sandbox_dir) / "_libs")],
            capture_output=True,
            timeout=60,
        )
    except Exception:
        pass


def _analyze_error(stderr: str, filepath: str) -> str:
    """Provide a brief analysis of the error for the user."""
    if not stderr:
        return "Process exited with non-zero code but no error output."

    lines = stderr.strip().split("\n")

    # Get the last few meaningful lines (usually the actual error)
    error_lines = [l for l in lines if l.strip()]
    if not error_lines:
        return "Unknown error."

    # Common error patterns
    last_line = error_lines[-1]

    if "ModuleNotFoundError" in last_line or "ImportError" in last_line:
        module = last_line.split("'")[-2] if "'" in last_line else "unknown"
        return (
            f"**Missing module**: `{module}`\n"
            f"The code imports a module that isn't installed. "
            f"Add it to requirements.txt or remove the dependency."
        )
    elif "SyntaxError" in last_line:
        return (
            f"**Syntax error** in `{filepath}`\n"
            f"The code has invalid Python syntax. Check indentation, "
            f"brackets, and quotes."
        )
    elif "NameError" in last_line:
        return (
            f"**Undefined variable/function**\n"
            f"A name is used before it's defined. Check import statements "
            f"and variable declarations."
        )
    elif "TypeError" in last_line:
        return (
            f"**Type mismatch**\n"
            f"A function was called with wrong arguments or types. "
            f"Check function signatures."
        )
    elif "FileNotFoundError" in last_line:
        return (
            f"**Missing file**\n"
            f"The code references a file that doesn't exist. "
            f"Check file paths and ensure all needed files are generated."
        )
    else:
        return f"**Error**: `{last_line}`"
