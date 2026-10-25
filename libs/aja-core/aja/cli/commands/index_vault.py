"""
AJA CLI Command: index-vault
============================
Incrementally indexes an Obsidian vault (markdown notes and structured memories)
into LanceDB using BGE-M3 1024D embeddings.
Usage: aja index-vault [--force] [--vault=PATH]
"""

import sys
from pathlib import Path
from typing import List

from aja.interface.modern import print_error, print_info, print_success


def cmd_index_vault(args: List[str] = None):
    """Indexes the user's Obsidian vault into LanceDB."""
    from aja.memory.vault_indexer import VaultIndexer

    args = args or []
    force = "--force" in args or "-f" in args
    vault_arg = next((a.split("=", 1)[1] for a in args if a.startswith("--vault=")), None)
    vault_path = Path(vault_arg) if vault_arg else None

    indexer = VaultIndexer(vault_path=vault_path)
    print_info(f"Scanning vault for indexing: {indexer.vault_path} (Force: {force})...")
    
    try:
        stats = indexer.index_vault(force=force)
        print_success("Vault indexing complete:")
        print(f"  * Total notes in vault : {stats['total_vault_notes']}")
        print(f"  * Newly indexed notes  : {stats['indexed_files']}")
        print(f"  * Chunks embedded      : {stats['indexed_chunks']}")
        print(f"  * Unmodified (skipped) : {stats['skipped_unmodified']}")
        print(f"  * Removed from index   : {stats['deleted_removed']}")
    except Exception as e:
        print_error(f"Vault indexing failed: {e}")
        sys.exit(1)
