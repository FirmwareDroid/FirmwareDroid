# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
"""
Filesystem permissions, SUID/SGID, debug artifact, and exposed credential/key analyzer.
"""
from __future__ import annotations

import os
import re
import stat
from typing import Any, Dict, List, Optional, Tuple

from firmware_security.base import (
    BaseFirmwareAnalyzer,
    FirmwareAnalyzerContext,
    build_finding,
    iter_safe_files,
    safe_read_text,
)
from model.FirmwareSecurityReport import FirmwareSecurityFinding

DEBUG_ARTIFACT_NAMES = {
    "su",
    "busybox",
    "gdbserver",
    "frida-server",
    "tcpdump",
    "strace",
    "nc",
    "netcat",
}

SENSITIVE_KEY_EXTS = (".key", ".pem", ".p12", ".pfx", ".jks", ".keystore")
CONFIG_TEXT_EXTS = (".conf", ".cfg", ".ini", ".xml", ".json", ".properties")
SECRET_PATTERNS = [
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private-key-pem", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    ("generic-password-kv", re.compile(r"(?i)\b(?:password|passwd|api_key|secret_key)\s*[:=]\s*['\"]?([^\s'\"]{8,})")),
]


class FilesystemArtifactAnalyzer(BaseFirmwareAnalyzer):
    """Audits POSIX modes (SUID/SGID, world-writable), debug tools, and exposed keys/secrets."""

    analyzer_name = "filesystem_artifacts"
    analyzer_version = "1.0.0"

    def analyze(
        self, context: FirmwareAnalyzerContext
    ) -> Tuple[List[FirmwareSecurityFinding], Dict[str, Any]]:
        findings: List[FirmwareSecurityFinding] = []
        files_checked = 0

        for part_name, part_dir in context.partition_dirs.items():
            if not part_dir or not os.path.isdir(part_dir):
                continue
            for abs_path, rel_path in iter_safe_files(part_dir):
                files_checked += 1
                fname_lower = abs_path.name.lower()
                rel_lower = rel_path.lower()

                try:
                    st = abs_path.stat(follow_symlinks=False)
                except OSError:
                    continue

                mode = st.st_mode
                if mode & stat.S_ISUID or mode & stat.S_ISGID:
                    findings.append(
                        build_finding(
                            finding_id=f"fs-suid-{part_name}-{rel_path}",
                            title=f"SUID/SGID Binary Detected ({abs_path.name})",
                            description=f"File '{rel_path}' has SUID/SGID bit set (mode {oct(stat.S_IMODE(mode))}).",
                            severity="high",
                            category="m3-authn-authz",
                            cwe="CWE-250",
                            partition_name=part_name,
                            file_path=rel_path,
                            snippet=f"mode={oct(stat.S_IMODE(mode))}",
                            remediation="Remove SUID/SGID bits and use SELinux domains/capabilities instead.",
                        )
                    )

                if mode & stat.S_IWOTH:
                    findings.append(
                        build_finding(
                            finding_id=f"fs-worldwrite-{part_name}-{rel_path}",
                            title=f"World-Writable File ({abs_path.name})",
                            description=f"File '{rel_path}' is world-writable (mode {oct(stat.S_IMODE(mode))}).",
                            severity="medium",
                            category="m8-security-misconfiguration",
                            cwe="CWE-732",
                            partition_name=part_name,
                            file_path=rel_path,
                            snippet=f"mode={oct(stat.S_IMODE(mode))}",
                        )
                    )

                if fname_lower in DEBUG_ARTIFACT_NAMES or fname_lower.endswith(".pdb"):
                    findings.append(
                        build_finding(
                            finding_id=f"fs-debug-tool-{part_name}-{rel_path}",
                            title=f"Debug/Rooting Artifact Present ({abs_path.name})",
                            description=f"Unexpected debug or rooting binary '{rel_path}' found in firmware image.",
                            severity="high" if fname_lower in ("su", "frida-server") else "medium",
                            category="m8-security-misconfiguration",
                            cwe="CWE-489",
                            partition_name=part_name,
                            file_path=rel_path,
                            snippet=rel_path,
                            remediation="Remove debugging/rooting binaries from production firmware.",
                        )
                    )

                if fname_lower.endswith(SENSITIVE_KEY_EXTS) and "/cacerts/" not in f"/{rel_lower}":
                    findings.append(
                        build_finding(
                            finding_id=f"fs-keyfile-{part_name}-{rel_path}",
                            title=f"Key/Keystore File in Firmware ({abs_path.name})",
                            description=f"Key or keystore artifact '{rel_path}' is present on the firmware partition.",
                            severity="medium",
                            category="m1-credential-usage",
                            cwe="CWE-798",
                            partition_name=part_name,
                            file_path=rel_path,
                            snippet=rel_path,
                        )
                    )

                if (
                    ("/etc/" in f"/{rel_lower}" or rel_lower.startswith("etc/"))
                    and fname_lower.endswith(CONFIG_TEXT_EXTS)
                    and st.st_size <= 512 * 1024
                ):
                    text = safe_read_text(abs_path, root_dir=part_dir, max_bytes=512 * 1024)
                    if text:
                        for pat_name, pat in SECRET_PATTERNS:
                            m = pat.search(text)
                            if m:
                                findings.append(
                                    build_finding(
                                        finding_id=f"fs-secret-{pat_name}-{part_name}-{rel_path}",
                                        title=f"Potential Hardcoded Secret ({pat_name}) in {abs_path.name}",
                                        description=f"Config file '{rel_path}' matched secret pattern '{pat_name}'.",
                                        severity="high" if pat_name != "generic-password-kv" else "medium",
                                        category="m1-credential-usage",
                                        cwe="CWE-798",
                                        partition_name=part_name,
                                        file_path=rel_path,
                                        snippet=m.group(0)[:128],
                                    )
                                )
                                break

        return findings, {"files_checked": files_checked}
