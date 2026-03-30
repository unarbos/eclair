#!/usr/bin/env python3
"""
Eclair SN66 — Miner Commitment Script

One-shot: commits your I2V Chutes slug to the chain and exits.
Once committed, your chute is PERMANENT for that hotkey.

Miners deploy an I2V chute on Chutes.ai that accepts:
  {"prompt": str, "image": str (base64), "fps": 16, "frames": 81, "resolution": "480p", "fast": true}
And returns video/mp4.

Usage:
    python miner.py \
        --chute-slug my-i2v-model \
        --wallet-name my_wallet \
        --hotkey-name my_hotkey \
        --network finney \
        --netuid 66
"""
import os
import sys
import json
import logging

import click

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("eclair.miner")


@click.command()
@click.option("--network", default=lambda: os.getenv("NETWORK", "finney"))
@click.option("--netuid", type=int, default=lambda: int(os.getenv("NETUID", "66")))
@click.option("--wallet-name", required=True, help="Bittensor wallet name")
@click.option("--wallet-path", default="~/.bittensor/wallets", help="Wallet directory")
@click.option("--hotkey-name", required=True, help="Hotkey name")
@click.option("--chute-slug", required=True, help="Your Chutes I2V slug (e.g. 'my-wan-i2v-model')")
@click.option("--force", is_flag=True, help="Skip existing-commitment check (DANGEROUS)")
def main(network, netuid, wallet_name, wallet_path, hotkey_name, chute_slug, force):
    """
    Commit your I2V chute slug to Eclair SN66.

    This is PERMANENT. Once committed, you cannot change your chute.
    One commitment per hotkey, forever.
    """
    import bittensor as bt

    # ── Validate slug format ───────────────────────────────────────────
    if not chute_slug or len(chute_slug) < 3:
        logger.error("Chute slug must be at least 3 characters")
        sys.exit(1)

    # ── Load wallet ────────────────────────────────────────────────────
    wallet = bt.Wallet(name=wallet_name, hotkey=hotkey_name, path=wallet_path)
    try:
        _ = wallet.hotkey
    except Exception as e:
        logger.error(f"Could not load wallet '{wallet_name}' hotkey '{hotkey_name}': {e}")
        logger.error("Create your wallet first with: btcli wallet create")
        sys.exit(1)

    subtensor = bt.Subtensor(network=network)

    # ── Check for existing commitment ──────────────────────────────────
    if not force:
        try:
            revealed = subtensor.get_all_revealed_commitments(netuid)
            hotkey_str = wallet.hotkey.ss58_address
            if hotkey_str in revealed and len(revealed[hotkey_str]) > 0:
                existing_block, existing_data = revealed[hotkey_str][0]
                logger.error("=" * 60)
                logger.error("COMMITMENT ALREADY EXISTS — CANNOT UPDATE")
                logger.error("=" * 60)
                logger.error(f"  Hotkey: {hotkey_str}")
                logger.error(f"  Block:  {existing_block}")
                logger.error(f"  Data:   {existing_data}")
                logger.error("")
                logger.error("One commitment per hotkey, permanently.")
                logger.error("To change chutes, register a new hotkey.")
                sys.exit(1)
        except Exception as e:
            logger.warning(f"Could not check existing commitments: {e}")

    # ── Commit on-chain ────────────────────────────────────────────────
    commit_data = json.dumps({"generator_chute": chute_slug})

    logger.info("")
    logger.info("=" * 60)
    logger.info("COMMITTING CHUTE (this is PERMANENT)")
    logger.info("=" * 60)
    logger.info(f"  Chute:    {chute_slug}")
    logger.info(f"  Endpoint: https://{chute_slug}.chutes.ai/generate")
    logger.info(f"  Hotkey:   {wallet.hotkey.ss58_address}")
    logger.info(f"  Network:  {network}")
    logger.info(f"  Netuid:   {netuid}")
    logger.info("")

    subtensor.set_reveal_commitment(
        wallet=wallet,
        netuid=netuid,
        data=commit_data,
        blocks_until_reveal=1,
    )

    logger.info("✓ Commitment submitted successfully!")
    logger.info("")
    logger.info("Your chute is now registered on Eclair SN66.")
    logger.info("The validator will start querying it in the next round.")
    logger.info("You CANNOT change this commitment — it is permanent.")
    logger.info("")
    logger.info("Make sure your chute is running and accessible:")
    logger.info(f"  https://{chute_slug}.chutes.ai/generate")


if __name__ == "__main__":
    main()
