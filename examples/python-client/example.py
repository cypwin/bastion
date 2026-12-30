"""BASTION Python client — basic usage example.

Prerequisites:
    pip install ../../clients/bastion-client/    # in this folder; not on PyPI yet

    Then run from anywhere. If BASTION is not at http://127.0.0.1:11434, put its
    address into the environment variable BASTION_URL.

Make sure BASTION is running and a model is available
(e.g., ollama pull llama3.1:8b).
"""
from __future__ import annotations

import asyncio
import os

from bastion_client import BastionClient


async def main() -> None:
    url = os.environ.get("BASTION_URL", "http://127.0.0.1:11434")
    async with BastionClient(base_url=url) as client:
        # Check GPU/VRAM status. A card that nobody can read has no figures
        vram = await client.check_vram()
        if vram.used_vram_gb is None or vram.total_vram_gb is None:
            print("VRAM: unknown, BASTION can't read the card")
        else:
            print(f"VRAM: {vram.used_vram_gb:.1f}/{vram.total_vram_gb:.1f} GB")
            print(f"Utilization: {vram.utilization_pct:.0f}%")
        print(f"Loaded models: {vram.loaded_models}")
        print()

        # Run inference with interactive priority
        print("Sending inference request...")
        result = await client.infer(
            "llama3.1:8b",
            "Explain what a GPU broker does in one sentence.",
            tier="interactive",
        )
        print(f"Response: {result['response']}")


if __name__ == "__main__":
    asyncio.run(main())
