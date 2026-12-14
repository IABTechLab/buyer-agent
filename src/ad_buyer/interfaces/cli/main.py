# Author: Green Mountain Systems AI Inc.
# Donated to IAB Tech Lab

"""CLI interface for the Ad Buyer System."""

import asyncio
import json
from pathlib import Path

# Load .env file before any other imports that might need env vars
from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=True))

import typer  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.progress import Progress, SpinnerColumn, TextColumn  # noqa: E402
from rich.table import Table  # noqa: E402

from ...clients.opendirect_client import OpenDirectClient  # noqa: E402
from ...config.settings import settings  # noqa: E402
from ...flows.deal_booking_flow import DealBookingFlow  # noqa: E402
from ...tools.research.product_search import ProductSearchTool  # noqa: E402

app = typer.Typer(
    name="ad-buyer",
    help="Advertising Buyer Agent CLI - Book deals using IAB OpenDirect standards",
    no_args_is_help=True,
)
console = Console()


def _open_deal_store():
    """Open the buyer's DealStore (DATABASE_URL), or None if it can't be opened.

    Booking from the CLI records deals in the same store as the REST API,
    so ``deals`` listings and later lifecycle commands can find them.
    """
    import sqlite3

    from ...storage.deal_store import DealStore

    try:
        store = DealStore(settings.database_url)
        store.connect()
        return store
    except (sqlite3.Error, OSError, ValueError, AttributeError) as e:
        console.print(f"[yellow]Deal store unavailable ({e}); deals will not be saved.[/yellow]")
        return None


def _create_client() -> OpenDirectClient:
    """Create OpenDirect client from settings.

    Base URL precedence: first SELLER_ENDPOINTS entry, then the legacy
    OPENDIRECT_BASE_URL — see ``Settings.resolve_seller_base_url``.
    """
    return OpenDirectClient(
        base_url=settings.resolve_seller_base_url(),
        oauth_token=settings.opendirect_token,
        api_key=settings.opendirect_api_key,
        account_id=settings.opendirect_account_id,
        advertiser_brand_id=settings.opendirect_advertiser_brand_id,
    )


@app.command()
def book(
    brief_file: Path = typer.Argument(
        ...,
        help="Path to campaign brief JSON file",
        exists=True,
        readable=True,
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        "-n",
        help="Preview recommendations without booking",
    ),
    auto_approve: bool = typer.Option(
        False,
        "--auto-approve",
        "-y",
        help="Automatically approve all recommendations",
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        help="Save results to JSON file",
    ),
) -> None:
    """Book advertising inventory based on campaign brief.

    Reads a campaign brief JSON file and runs the full booking workflow:
    1. Budget allocation across channels
    2. Inventory research by channel specialists
    3. Recommendation consolidation
    4. Human approval (unless --auto-approve)
    5. Booking execution
    """
    # Load brief
    try:
        with open(brief_file) as f:
            brief = json.load(f)
    except json.JSONDecodeError as e:
        console.print(f"[red]Error parsing campaign brief:[/red] {e}")
        raise typer.Exit(1)

    console.print(
        Panel(
            f"[bold blue]Campaign:[/bold blue] {brief.get('name', 'Unnamed')}\n"
            f"[bold]Budget:[/bold] ${brief.get('budget', 0):,.2f}\n"
            f"[bold]Flight:[/bold] {brief.get('start_date')} to {brief.get('end_date')}",
            title="Loading Campaign Brief",
        )
    )

    if dry_run:
        console.print("[yellow]DRY RUN MODE - No bookings will be made[/yellow]\n")

    # Initialize flow — pass initial state via constructor (CrewAI 1.10.1 removed flow.state setter).  # noqa: E501
    client = _create_client()
    store = None if dry_run else _open_deal_store()
    flow = DealBookingFlow(client, store=store, campaign_brief=brief)

    # Run the flow
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        task = progress.add_task("Running booking workflow...", total=None)

        try:
            result = flow.kickoff()
            progress.update(task, description="Workflow complete")
        except Exception as e:  # noqa: BLE001 - CLI top-level handler; must show any error to user
            console.print(f"[red]Error running workflow:[/red] {e}")
            raise typer.Exit(1)

    # Show budget allocation
    console.print("\n[bold]Budget Allocation:[/bold]")
    alloc_table = Table()
    alloc_table.add_column("Channel", style="cyan")
    alloc_table.add_column("Budget", justify="right", style="green")
    alloc_table.add_column("Percentage", justify="right")
    alloc_table.add_column("Rationale")

    for channel, alloc in flow.state.budget_allocations.items():
        alloc_table.add_row(
            channel.replace("_", " ").title(),
            f"${alloc.budget:,.2f}",
            f"{alloc.percentage:.1f}%",
            alloc.rationale[:50] + "..." if len(alloc.rationale) > 50 else alloc.rationale,
        )

    console.print(alloc_table)

    # Show recommendations
    if flow.state.pending_approvals:
        console.print("\n[bold]Recommendations:[/bold]")
        rec_table = Table()
        rec_table.add_column("#", style="dim")
        rec_table.add_column("Channel", style="cyan")
        rec_table.add_column("Product", style="magenta")
        rec_table.add_column("Publisher")
        rec_table.add_column("Impressions", justify="right")
        rec_table.add_column("CPM", justify="right")
        rec_table.add_column("Cost", justify="right", style="green")

        for i, rec in enumerate(flow.state.pending_approvals, 1):
            rec_table.add_row(
                str(i),
                rec.channel.replace("_", " ").title(),
                rec.product_name[:30],
                rec.publisher[:20],
                f"{rec.impressions:,}",
                f"${rec.cpm:.2f}",
                f"${rec.cost:,.2f}",
            )

        console.print(rec_table)

        # Calculate totals
        total_imps = sum(r.impressions for r in flow.state.pending_approvals)
        total_cost = sum(r.cost for r in flow.state.pending_approvals)
        console.print(f"\n[bold]Total:[/bold] {total_imps:,} impressions, ${total_cost:,.2f}")

        # Handle approval
        if dry_run:
            console.print("\n[yellow]Dry run complete. No bookings made.[/yellow]")
        elif auto_approve:
            console.print("\n[green]Auto-approving all recommendations...[/green]")
            result = flow.approve_all()
            _show_booking_result(result, flow.state.booked_lines)
        else:
            # Interactive approval
            approve = typer.confirm("\nApprove all recommendations?")
            if approve:
                result = flow.approve_all()
                _show_booking_result(result, flow.state.booked_lines)
            else:
                console.print("[yellow]Booking cancelled.[/yellow]")

    else:
        console.print("\n[yellow]No recommendations generated.[/yellow]")

    # Show errors if any
    if flow.state.errors:
        console.print("\n[red]Errors:[/red]")
        for error in flow.state.errors:
            console.print(f"  - {error}")

    # Save output if requested
    if output:
        output_data = {
            "status": flow.get_status(),
            "recommendations": [r.model_dump() for r in flow.state.pending_approvals],
            "booked_lines": [b.model_dump() for b in flow.state.booked_lines],
        }
        with open(output, "w") as f:
            json.dump(output_data, f, indent=2, default=str)
        console.print(f"\n[green]Results saved to {output}[/green]")


def _show_booking_result(result: dict, booked_lines: list | None = None) -> None:
    """Display booking execution result, including the seller-issued deal IDs."""
    status = result.get("status")
    if status == "success":
        console.print(
            Panel(
                f"[green]Bookings Executed Successfully![/green]\n\n"
                f"Lines Booked: {result.get('booked', 0)}\n"
                f"Total Impressions: {result.get('total_impressions', 0):,}\n"
                f"Total Cost: ${result.get('total_cost', 0):,.2f}",
                title="Booking Complete",
            )
        )
        if booked_lines:
            deals = Table(title="Booked Deals")
            deals.add_column("Deal ID (seller-issued)", style="bold green")
            deals.add_column("Product", style="magenta")
            deals.add_column("Seller")
            deals.add_column("Impressions", justify="right")
            deals.add_column("CPM", justify="right")
            deals.add_column("Cost", justify="right", style="green")
            for line in booked_lines:
                deals.add_row(
                    line.deal_id,
                    line.product_name[:30],
                    line.seller_id or "",
                    f"{line.impressions:,}",
                    f"${line.cpm:.2f}" if line.cpm is not None else "on request",
                    f"${line.cost:,.2f}",
                )
            console.print(deals)
    elif status == "pending_seller_approval":
        console.print(
            Panel(
                "[yellow]Waiting for seller approval.[/yellow] The seller is holding "
                "these bookings for its operator; no Deal ID is issued until they "
                "approve.",
                title="Pending Seller Approval",
            )
        )
    else:
        failures = result.get("failed") or []
        if result.get("error"):
            console.print(f"[red]Booking failed:[/red] {result['error']}")
        elif failures:
            # The reasons are listed per line below.
            console.print("[red]Booking failed.[/red]")
        else:
            console.print("[red]Booking failed:[/red] Unknown error")
    for failure in result.get("failed") or []:
        console.print(
            f"[red]Not booked:[/red] {failure.get('product_id', '')}: {_failure_reason(failure)}"
        )

    pending = result.get("pending_seller_approval") or []
    if pending:
        console.print(f"\n[yellow]Pending seller approval ({len(pending)}):[/yellow]")
        for entry in pending:
            console.print(
                f"  - {entry.get('product_id', '')} | quote {entry.get('quote_id')} | "
                f"approval {entry.get('approval_id') or 'n/a'}"
            )


def _failure_reason(failure: dict) -> str:
    """Readable reason for a line that wasn't booked.

    A line can carry one ``error``, or ``details``: the orchestrator's
    per-seller failures (``seller_id``, ``error``, ``error_code``).
    """
    if failure.get("error"):
        return str(failure["error"])
    details = failure.get("details")
    if not isinstance(details, list):
        return str(details) if details else "unknown reason"
    reasons = []
    for d in details:
        if not isinstance(d, dict):
            reasons.append(str(d))
            continue
        code, error = d.get("error_code"), d.get("error")
        # Both when there are both: the code says what kind of failure it
        # was (e.g. a substitute held for approval), the error says why.
        reason = f"{code}: {error}" if code and error else str(error or code or "unknown reason")
        reasons.append(f"{d['seller_id']}: {reason}" if d.get("seller_id") else reason)
    return "; ".join(reasons) or "unknown reason"


@app.command()
def search(
    channel: str | None = typer.Option(
        None,
        "--channel",
        "-c",
        help="Channel: display, video, mobile, ctv",
    ),
    format: str | None = typer.Option(
        None,
        "--format",
        "-f",
        help="Ad format: banner, video, interstitial",
    ),
    min_price: float | None = typer.Option(
        None,
        "--min-price",
        help="Minimum CPM price",
    ),
    max_price: float | None = typer.Option(
        None,
        "--max-price",
        help="Maximum CPM price",
    ),
    limit: int = typer.Option(
        10,
        "--limit",
        "-l",
        help="Maximum results to return",
    ),
) -> None:
    """Search available advertising inventory.

    Query the OpenDirect API for available products matching the criteria.
    """
    client = _create_client()
    tool = ProductSearchTool(client)

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        progress.add_task(f"Searching {channel or 'all'} inventory...", total=None)

        result = tool._run(
            channel=channel,
            format=format,
            min_price=min_price,
            max_price=max_price,
            limit=limit,
        )

    console.print(result)


@app.command()
def status(
    order_id: str = typer.Argument(..., help="Order ID to check"),
    account_id: str = typer.Option(
        ...,
        "--account",
        "-a",
        help="Account ID",
    ),
) -> None:
    """Check status of an order and its lines."""
    client = _create_client()

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        progress.add_task("Fetching order status...", total=None)

        try:
            order = asyncio.run(client.get_order(account_id, order_id))
            lines = asyncio.run(client.list_lines(account_id, order_id))
        except Exception as e:  # noqa: BLE001 - CLI top-level handler; must show any error to user
            console.print(f"[red]Error fetching order:[/red] {e}")
            raise typer.Exit(1)

    # Show order
    console.print(
        Panel(
            f"[bold]Order ID:[/bold] {order.id}\n"
            f"[bold]Name:[/bold] {order.name}\n"
            f"[bold]Status:[/bold] {order.order_status.value}\n"
            f"[bold]Budget:[/bold] {order.currency} {order.budget:,.2f}\n"
            f"[bold]Flight:[/bold] {order.start_date.date()} to {order.end_date.date()}",
            title="Order Details",
        )
    )

    # Show lines
    if lines:
        console.print("\n[bold]Line Items:[/bold]")
        table = Table()
        table.add_column("Line ID", style="cyan")
        table.add_column("Name")
        table.add_column("Status", style="magenta")
        table.add_column("Quantity", justify="right")
        table.add_column("Rate", justify="right")
        table.add_column("Cost", justify="right", style="green")

        for line in lines:
            cost = line.cost or (line.quantity / 1000 * line.rate)
            table.add_row(
                line.id or "N/A",
                line.name[:30],
                line.booking_status.value,
                f"{line.quantity:,}",
                f"${line.rate:.2f}",
                f"${cost:,.2f}",
            )

        console.print(table)
    else:
        console.print("\n[yellow]No line items found.[/yellow]")


@app.command()
def chat() -> None:
    """Start interactive chat session with the buyer agent.

    Launch a conversational interface to interact with the ad buying system
    using natural language. Connects to all seller agents configured in
    SELLER_ENDPOINTS environment variable.
    """
    from ..chat.main import ChatInterface

    console.print(
        Panel(
            "[bold blue]Ad Buyer Chat Interface[/bold blue]\n\n"
            "Type your requests in natural language.\n"
            "Examples:\n"
            "  - 'Get me quotes for product PROD-123'\n"
            "  - 'Book product PROD-123 within a $5,000 budget'\n"
            "  - 'What sellers are connected right now?'\n\n"
            "Type 'quit' or 'exit' to leave.",
            title="Welcome",
        )
    )

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        console=console,
    ) as progress:
        progress.add_task("Connecting to seller agents...", total=None)
        chat_interface = ChatInterface()

    # Show connected sellers
    sellers = chat_interface.get_connected_sellers()
    if sellers:
        console.print("\n[bold]Connected Seller Agents:[/bold]")
        for s in sellers:
            status = "[green]✓[/green]" if s["connected"] else f"[red]✗ {s['error'][:30]}[/red]"
            console.print(f"  {status} [cyan]{s['name']}[/cyan] ({s['url']})")
            tools = s["capabilities"].get("tools", [])
            if tools:
                console.print(f"      Tools: [dim]{', '.join(tools)}[/dim]")
        console.print()
    else:
        console.print("[yellow]No sellers configured. Add SELLER_ENDPOINTS to .env[/yellow]")

    while True:
        try:
            user_input = console.input("\n[bold green]You:[/bold green] ")
        except (KeyboardInterrupt, EOFError):
            break

        if user_input.lower() in ["quit", "exit", "q"]:
            break

        if not user_input.strip():
            continue

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            progress.add_task("Thinking...", total=None)
            response = chat_interface.process_message(user_input)

        console.print(f"\n[bold blue]Agent:[/bold blue] {response}")

    console.print("\n[dim]Goodbye![/dim]")


@app.command("create-operator-key")
def create_operator_key(
    label: str = typer.Option(
        "Operator key",
        "--label",
        "-l",
        help="Human-readable label for the key",
    ),
    expires_in_days: int | None = typer.Option(
        None,
        "--expires-in-days",
        "-e",
        help="Days until the key expires (default: never)",
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        "-q",
        help="Print only the key, for scripting (e.g. KEY=$(... --quiet))",
    ),
) -> None:
    """Mint an OPERATOR-role API key directly in storage (bootstrap).

    Operator keys are required for all non-public REST endpoints and for
    MCP tools over HTTP. This command writes directly to storage — no
    network surface — so it is the safe way to create the FIRST operator
    key. Subsequent operator keys can be minted via
    POST /auth/api-keys/operator using an existing operator credential.
    """
    from ...auth.factory import get_operator_key_service, reset_operator_key_service
    from ...models.api_key import OperatorApiKeyCreateRequest

    try:
        service = get_operator_key_service(force_new=True)
        response = service.create_operator_key(
            OperatorApiKeyCreateRequest(
                label=label,
                expires_in_days=expires_in_days,
            )
        )
    except Exception as exc:
        console.print(f"[red]Failed to create operator key: {exc}[/red]")
        raise typer.Exit(1) from exc
    finally:
        reset_operator_key_service()

    if quiet:
        # Bare key on stdout so callers can capture it without parsing panels.
        # flush=True: the ``__main__`` path exits via os._exit(), which skips
        # buffer flushing, and command substitution makes stdout a pipe.
        print(response.api_key, flush=True)
        return

    console.print(Panel("Operator API key created", title="Bootstrap"))
    console.print(f"Key ID:  [cyan]{response.key_id}[/cyan]")
    console.print(f"Label:   {response.label}")
    if response.expires_at:
        console.print(f"Expires: {response.expires_at}")
    console.print(f"\n[bold]API key (shown once — store securely):[/bold]\n{response.api_key}")
    console.print(
        "\nUse it on admin endpoints and MCP:\n"
        "  Authorization: Bearer <key>   or   X-Api-Key: <key>\n"
        "Run this with the same DATABASE_URL (.env) as the server so the\n"
        "key lands in the database the server reads."
    )


@app.command("list-operator-keys")
def list_operator_keys(
    include_inactive: bool = typer.Option(
        False,
        "--include-inactive",
        "-a",
        help="Include revoked/expired operator keys",
    ),
) -> None:
    """List OPERATOR-role API keys (metadata only, no secrets).

    Reads directly from storage — same bootstrap surface as
    ``create-operator-key`` / ``delete-operator-key``. Secrets are never
    shown (they are only printed once at creation time).
    """
    from ...auth.factory import get_operator_key_service, reset_operator_key_service

    try:
        service = get_operator_key_service(force_new=True)
        keys = service.list_operator_keys(include_inactive=include_inactive)
    except Exception as exc:
        console.print(f"[red]Failed to list operator keys: {exc}[/red]")
        raise typer.Exit(1) from exc
    finally:
        reset_operator_key_service()

    if not keys:
        console.print("[yellow]No operator keys found.[/yellow]")
        if not include_inactive:
            console.print("Tip: pass --include-inactive to show revoked/expired keys.")
        return

    table = Table(title="Operator API Keys")
    table.add_column("Key ID", style="cyan")
    table.add_column("Label")
    table.add_column("Active")
    table.add_column("Created")
    table.add_column("Expires")
    table.add_column("Last used")
    table.add_column("Uses", justify="right")

    for info in keys:
        table.add_row(
            info.key_id,
            info.label or "",
            "[green]yes[/green]" if info.is_active else "[red]no[/red]",
            info.created_at.isoformat() if info.created_at else "",
            info.expires_at.isoformat() if info.expires_at else "never",
            info.last_used_at.isoformat() if info.last_used_at else "never",
            str(info.use_count),
        )

    console.print(table)


@app.command("delete-operator-key")
def delete_operator_key(
    label: str | None = typer.Option(
        None,
        "--label",
        "-l",
        help="Label of the active operator key to revoke",
    ),
    key_id: str | None = typer.Option(
        None,
        "--key-id",
        "-k",
        help="Key id to revoke (e.g. key-a1b2c3d4); takes precedence over --label",
    ),
) -> None:
    """Revoke an OPERATOR-role API key directly in storage (bootstrap).

    Soft-revokes the key so it can no longer authenticate, and frees its
    label for reuse by ``ad-buyer create-operator-key``. Provide
    ``--key-id`` or ``--label`` (key-id wins if both are set).
    """
    from ...auth.factory import get_operator_key_service, reset_operator_key_service

    if not key_id and not label:
        console.print("[red]Provide --key-id or --label[/red]")
        raise typer.Exit(1)

    try:
        service = get_operator_key_service(force_new=True)
        info = service.delete_operator_key(key_id=key_id, label=label)
    except Exception as exc:
        console.print(f"[red]Failed to delete operator key: {exc}[/red]")
        raise typer.Exit(1) from exc
    finally:
        reset_operator_key_service()

    console.print(Panel("Operator API key revoked", title="Bootstrap"))
    console.print(f"Key ID:  [cyan]{info.key_id}[/cyan]")
    console.print(f"Label:   {info.label}")
    console.print(
        "\nThe key can no longer authenticate. Its label may be reused with\n"
        "`ad-buyer create-operator-key --label ...`."
    )


@app.command()
def init() -> None:
    """Initialize a new campaign brief template.

    Creates a sample campaign_brief.json file that you can edit.
    """
    template = {
        "name": "My Campaign",
        "objectives": ["brand awareness", "reach"],
        "budget": 50000,
        "start_date": "2025-02-01",
        "end_date": "2025-02-28",
        "target_audience": {
            "age": "25-54",
            "gender": "all",
            "geo": ["US"],
            "interests": ["technology", "business"],
        },
        "kpis": {
            "viewability": 70,
            "brand_safety": True,
        },
        "channels": ["branding", "ctv", "performance"],
    }

    output_path = Path("campaign_brief.json")
    if output_path.exists():
        overwrite = typer.confirm(f"{output_path} already exists. Overwrite?")
        if not overwrite:
            raise typer.Exit(0)

    with open(output_path, "w") as f:
        json.dump(template, f, indent=2)

    console.print(f"[green]Created {output_path}[/green]")
    console.print("\nEdit this file with your campaign details, then run:")
    console.print(f"  [cyan]ad-buyer book {output_path}[/cyan]")


if __name__ == "__main__":
    import os

    try:
        app()
    except SystemExit as e:
        os._exit(e.code if isinstance(e.code, int) else 0)
    os._exit(0)
