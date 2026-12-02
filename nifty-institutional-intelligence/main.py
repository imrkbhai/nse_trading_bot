"""CLI entry point."""
from __future__ import annotations
from datetime import date, datetime
import click
from src.analytics.pipeline import AnalyticsPipeline
from src.database import Repository
from src.utils.logger import get_logger

logger = get_logger("main")


@click.group()
def cli():
    """Nifty Institutional Intelligence CLI."""


@cli.command()
@click.option("--date", "on_date", default=None, help="YYYY-MM-DD (default today).")
@click.option("--symbol", default="NIFTY")
def run(on_date, symbol):
    """Run analytics for a stored trading day."""
    d = date.today() if on_date is None else datetime.strptime(on_date, "%Y-%m-%d").date()
    AnalyticsPipeline(Repository()).run(d, symbol)
    logger.info("Done.")


@cli.command()
def smoke():
    """Run the sample-data smoke test."""
    import smoke_test  # noqa: F401


if __name__ == "__main__":
    cli()
