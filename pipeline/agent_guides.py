"""What a project's own AGENTS.md files say of their folders: the first paragraph under the title."""

from __future__ import annotations

import re
from pathlib import Path

from pipeline import repo_files

#: What ``code-intel setup`` keeps in such a file (code_intel.agent.setup, code_intel.skills.install). It is about us and not about the
#: folder, and it comes after the graph is built.
_WRITTEN_BY_US = re.compile(r"<!-- (code-intel(?:-\w+)?):start -->.*?<!-- \1:end -->", re.DOTALL)


def folder_purposes(repo_path: Path) -> dict[str, str]:
    """The paragraph by folder, relative to ``repo_path``."""
    intents: dict[str, str] = {}
    guides = repo_files.named(repo_path, "AGENTS.md")
    repo_files.look_for_listed(repo_path, "AGENTS.md")
    for agents_file in guides:
        try:
            text = repo_files.read_text(repo_path, agents_file)
        except OSError:
            continue

        directory = str(agents_file.parent.relative_to(repo_path))
        lines = _WRITTEN_BY_US.sub("", text).splitlines()

        # Skip title line (starts with #) and any blank lines after it
        para_lines: list[str] = []
        past_title = False
        for line in lines:
            if not past_title:
                if line.startswith("#"):
                    past_title = True
                continue
            # Skip blank lines between title and first paragraph
            if not para_lines and not line.strip():
                continue
            # Stop at next blank line or heading after collecting paragraph
            if para_lines and (not line.strip() or line.startswith("##")):
                break
            para_lines.append(line.strip())

        if para_lines:
            intents[directory] = " ".join(para_lines)

    return intents
