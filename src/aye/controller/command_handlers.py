import os
import shlex
from pathlib import Path
from typing import Optional, Any, List

from prompt_toolkit import PromptSession
from rich import print as rprint
from rich.console import Console

from aye.model.auth import get_user_config, set_user_config, delete_user_config
from aye.model.config import MODELS
from aye.model.attachments import IMAGE_EXTENSIONS
from aye.model.tools import tools_enabled
from aye.presenter.repl_ui import print_error, print_attachment_summary
from aye.controller.llm_invoker import invoke_llm
from aye.controller.llm_handler import process_llm_response, handle_llm_error
from aye.controller.shell_capture import maybe_attach_shell_result, SHELLCAP_KEY

# Config keys for the auto-test loop.  These must match the keys read by
# aye.controller.test_loop (auto_test_enabled / auto_test_max_rounds).
AUTO_TEST_KEY = "auto_test"
AUTO_TEST_MAX_ROUNDS_KEY = "auto_test_max_rounds"

# Matches the clamp applied in test_loop.auto_test_max_rounds().
AUTO_TEST_MIN_ROUNDS = 1
AUTO_TEST_MAX_ROUNDS = 10

# Config key for the LLM tool kill-switch. This matches aye.model.tools.tools_enabled().
TOOLS_KEY = "tools"


def _refresh_project_backends(conf: Any) -> None:
    """Rebuild project-scoped backends after the working directory changes."""
    from aye.model import snapshot

    snapshot.reset_backend()
    snapshot.get_backend(root=conf.root)

    old_index = getattr(conf, "index_manager", None)
    if old_index is not None:
        try:
            old_index.shutdown()
        except Exception:
            pass
        conf.index_manager = None

    # Only rebuild the vector index for a real config object. Tests frequently
    # pass a Mock as ``conf``; creating an IndexManager from mocked attributes
    # would be both slow and meaningless.
    file_mask = getattr(conf, "file_mask", None)
    verbose = getattr(conf, "verbose", None)
    if not isinstance(file_mask, str) or not isinstance(verbose, bool):
        conf.use_rag = False
        return

    try:
        from aye.controller import commands

        is_small, _ = commands._is_small_project(conf.root, file_mask, verbose)
    except Exception:
        conf.use_rag = False
        return

    conf.use_rag = not is_small
    if not is_small:
        try:
            from aye.model.index_manager.index_manager import IndexManager

            conf.index_manager = IndexManager(
                conf.root, file_mask, verbose=verbose
            )
        except Exception as exc:
            print_error(exc)


def handle_cd_command(tokens: list[str], conf: Any) -> bool:
    """Handle 'cd' command: change directory and update conf.root."""
    if len(tokens) < 2:
        target_dir = str(Path.home())
    else:
        target_dir = ' '.join(tokens[1:]).strip()
        if (
            len(target_dir) >= 2
            and target_dir[0] == target_dir[-1]
            and target_dir[0] in {'"', "'"}
        ):
            target_dir = target_dir[1:-1]
    try:
        os.chdir(target_dir)
        conf.root = Path.cwd()
        _refresh_project_backends(conf)
        rprint(str(conf.root))
        return True
    except Exception as e:
        print_error(e)
        return False


def handle_model_command(session: Optional[PromptSession], models: list, conf: Any, tokens: list):
    """Handle the 'model' command for model selection."""
    if len(tokens) > 1:
        try:
            num = int(tokens[1])
            if 1 <= num <= len(models):
                selected_id = models[num - 1]["id"]

                # Check if this is an offline model and trigger download if needed
                selected_model = models[num - 1]
                if selected_model.get("type") == "offline":
                    download_response = conf.plugin_manager.handle_command("download_offline_model", {
                        "model_id": selected_id,
                        "model_name": selected_model["name"],
                        "size_gb": selected_model.get("size_gb", 0)
                    })
                    if download_response and not download_response.get("success", True):
                        rprint(f"[red]Failed to download model: {download_response.get('error', 'Unknown error')}[/]")
                        return

                conf.selected_model = selected_id
                set_user_config("selected_model", selected_id)
                rprint(f"[green]Selected model: {models[num - 1]['name']}[/]")
            else:
                rprint("[red]Invalid model number.[/]")
        except ValueError:
            rprint("[red]Invalid input. Use a number.[/]")
        return

    current_id = conf.selected_model
    current_name = next((m['name'] for m in models if m['id'] == current_id), "Unknown")

    rprint(f"[yellow]Currently selected:[/] {current_name}\n")
    rprint("[yellow]Available models:[/]")
    for i, m in enumerate(models, 1):
        model_info = f"  {i}. {m['name']}"
        if m.get("type") == "offline":
            size_gb = m.get("size_gb", 0)
            model_info += f" [{size_gb}GB download]"
        rprint(model_info)
    rprint("")

    if not session:
        return

    choice = session.prompt("Enter model number to select (or Enter to keep current): ").strip()
    if choice:
        try:
            num = int(choice)
            if 1 <= num <= len(models):
                selected_id = models[num - 1]["id"]

                # Check if this is an offline model and trigger download if needed
                selected_model = models[num - 1]
                if selected_model.get("type") == "offline":
                    download_response = conf.plugin_manager.handle_command("download_offline_model", {
                        "model_id": selected_id,
                        "model_name": selected_model["name"],
                        "size_gb": selected_model.get("size_gb", 0)
                    })
                    if download_response and not download_response.get("success", True):
                        rprint(f"[red]Failed to download model: {download_response.get('error', 'Unknown error')}[/]")
                        return

                conf.selected_model = selected_id
                set_user_config("selected_model", selected_id)
                rprint(f"[green]Selected: {models[num - 1]['name']}[/]")
            else:
                rprint("[red]Invalid number.[/]")
        except ValueError:
            rprint("[red]Invalid input.[/]")


def handle_verbose_command(tokens: list):
    """Handle the 'verbose' command."""
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("on", "off"):
            set_user_config("verbose", val)
            rprint(f"[green]Verbose mode set to {val.title()}[/]")
        else:
            rprint("[red]Usage: verbose on|off[/]")
    else:
        current = get_user_config("verbose", "off")
        rprint(f"[yellow]Verbose mode is {current.title()}[/]")


def handle_sslverify_command(tokens: list):
    """Handle the undocumented 'sslverify' command (TLS cert verification for API calls)."""
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("on", "off"):
            set_user_config("sslverify", val)
            rprint(f"[green]SSL verify set to {val.title()}[/]")
        else:
            rprint("[red]Usage: sslverify on|off[/]")
    else:
        current = get_user_config("sslverify", "on")
        rprint(f"[yellow]SSL verify is {str(current).title()}[/]")


def handle_debug_command(tokens: list):
    """Handle the 'debug' command."""
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("on", "off"):
            set_user_config("debug", val)
            rprint(f"[green]Debug mode set to {val.title()}[/]")
        else:
            rprint("[red]Usage: debug on|off[/]")
    else:
        current = get_user_config("debug", "off")
        rprint(f"[yellow]Debug mode is {current.title()}[/]")


def handle_autodiff_command(tokens: list):
    """Handle the 'autodiff' command for toggling automatic diff display.

    When autodiff is enabled, diffs are automatically displayed for every
    file modified by an LLM response.
    """
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("on", "off"):
            set_user_config("autodiff", val)
            rprint(f"[green]Autodiff set to {val.title()}[/]")
        else:
            rprint("[red]Usage: autodiff on|off[/]")
    else:
        current = get_user_config("autodiff", "off")
        rprint(f"[yellow]Autodiff is {current.title()}[/]")
        rprint("[dim]When on, diffs are shown automatically after each LLM file update.[/]")


def handle_autotest_command(tokens: list) -> None:
    """Handle the 'autotest' command for the auto-test loop.

    Consolidates what was previously config-file-only into the same command
    shape as ``verbose`` / ``debug`` / ``autodiff`` (boolean toggle) plus a
    value sub-command for the repair-round budget, like ``shellcap``.

    Usage:
        autotest                 - Show current state and round budget
        autotest on|off          - Enable/disable the auto-test loop
        autotest rounds <1-10>   - Set the repair-round budget

    Config keys written (read by aye.controller.test_loop):
        auto_test
        auto_test_max_rounds

    Environment variables (AYE_AUTO_TEST, AYE_AUTO_TEST_MAX_ROUNDS) still take
    precedence for the current session; the user is told when that is the case.
    """
    from aye.controller.test_loop import auto_test_enabled, auto_test_max_rounds

    def _usage() -> None:
        rprint("[red]Usage: autotest on|off[/]")
        rprint(f"[red]       autotest rounds <{AUTO_TEST_MIN_ROUNDS}-{AUTO_TEST_MAX_ROUNDS}>[/]")

    if len(tokens) > 1:
        val = tokens[1].lower()

        if val in ("on", "off"):
            set_user_config(AUTO_TEST_KEY, val)
            rprint(f"[green]Auto-test set to {val.title()}[/]")
            if os.environ.get("AYE_AUTO_TEST"):
                rprint(
                    "[yellow]Note: AYE_AUTO_TEST is set and overrides this "
                    "setting for the current session.[/]"
                )
            return

        if val == "rounds":
            if len(tokens) < 3 or not tokens[2].isdigit():
                _usage()
                return

            num = int(tokens[2])
            if not AUTO_TEST_MIN_ROUNDS <= num <= AUTO_TEST_MAX_ROUNDS:
                rprint(
                    f"[red]Error:[/] rounds must be between "
                    f"{AUTO_TEST_MIN_ROUNDS} and {AUTO_TEST_MAX_ROUNDS}."
                )
                return

            set_user_config(AUTO_TEST_MAX_ROUNDS_KEY, str(num))
            rprint(f"[green]Auto-test repair rounds set to {num}[/]")
            if os.environ.get("AYE_AUTO_TEST_MAX_ROUNDS"):
                rprint(
                    "[yellow]Note: AYE_AUTO_TEST_MAX_ROUNDS is set and "
                    "overrides this setting for the current session.[/]"
                )
            return

        _usage()
        return

    current = "On" if auto_test_enabled() else "Off"
    rprint(f"[yellow]Auto-test is {current}[/]")
    rprint(f"[yellow]Auto-test repair rounds: {auto_test_max_rounds()}[/]")
    rprint(
        "[dim]When on, tests are generated and run automatically after the AI "
        "writes code, and failures are repaired until green or the round "
        "budget is spent.[/]"
    )


def handle_tools_command(tokens: list) -> None:
    """Handle the 'tools' command for the LLM tool kill-switch.

    Usage:
        tools         - Show whether model-initiated tools are enabled
        tools on|off  - Enable/disable model-initiated tools

    This writes the ``tools`` config key consumed by ``aye.model.tools.tools_enabled``.
    ``AYE_TOOLS`` still takes precedence for the current process.
    """
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("on", "off"):
            set_user_config(TOOLS_KEY, val)
            rprint(f"[green]Tools set to {val.title()}[/]")
            if os.environ.get("AYE_TOOLS"):
                rprint(
                    "[yellow]Note: AYE_TOOLS is set and overrides this "
                    "setting for the current session.[/]"
                )
        else:
            rprint("[red]Usage: tools on|off[/]")
        return

    current = "On" if tools_enabled() else "Off"
    rprint(f"[yellow]Tools are {current}[/]")
    if os.environ.get("AYE_TOOLS"):
        rprint("[dim]Effective value is from AYE_TOOLS, which overrides ~/.ayecfg.[/]")
    rprint(
        "[dim]When off, no model-initiated tools are offered. Shell permission "
        "mode is controlled separately by Shift+Tab / tool_permission.[/]"
    )


def handle_shellcap_command(tokens: list):
    """Handle the 'shellcap' command for configuring shell output capture mode.

    Controls when shell command output is captured and attached to the next AI prompt:
    - 'none' (default): Do not capture any shell output
    - 'fail': Only capture output from failing commands
    - 'all': Capture output from all shell commands regardless of exit code
    """
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("none", "fail", "all"):
            set_user_config(SHELLCAP_KEY, val)
            if val == "none":
                rprint("[green]Shell capture set to 'none' (disabled)[/]")
            elif val == "fail":
                rprint("[green]Shell capture set to 'fail' (only failing commands)[/]")
            else:
                rprint("[green]Shell capture set to 'all' (all commands)[/]")
        else:
            rprint("[red]Usage: shellcap none|fail|all[/]")
            rprint("[dim]  none - Do not capture any shell output (default)[/]")
            rprint("[dim]  fail - Only capture output from failing commands[/]")
            rprint("[dim]  all  - Capture output from all shell commands[/]")
    else:
        current = get_user_config(SHELLCAP_KEY, "none")
        rprint(f"[yellow]Shell capture mode is '{current}'[/]")
        if current == "none":
            rprint("[dim]Shell output is not captured or attached to AI prompts.[/]")
        elif current == "fail":
            rprint("[dim]Only failing shell commands will be captured and attached to the next AI prompt.[/]")
        else:
            rprint("[dim]All shell command output will be captured and attached to the next AI prompt.[/]")


def handle_completion_command(tokens: list) -> Optional[str]:
    """Handle the 'completion' command for switching completion styles.

    Returns:
        The new completion style if changed ('readline' or 'multi'), None otherwise.
    """
    if len(tokens) > 1:
        val = tokens[1].lower()
        if val in ("readline", "multi"):
            set_user_config("completion_style", val)
            rprint(f"[green]Completion style set to {val.title()}[/]")
            return val
        else:
            rprint("[red]Usage: completion readline|multi[/]")
            rprint("[yellow]  readline - Traditional readline-like completion (default)[/]")
            rprint("[yellow]  multi    - Multi-column completion with complete-while-typing[/]")
            return None
    else:
        current = get_user_config("completion_style", "readline")
        rprint(f"[yellow]Completion style is {current.title()}[/]")
        rprint("[yellow]Use 'completion readline' or 'completion multi' to change[/]")
        return None


def handle_llm_command(session: Optional[PromptSession], tokens: list[str]) -> None:
    """Handle the 'llm' command for configuring OpenAI-compatible local model endpoint.

    Usage:
        llm         - Interactively configure URL, key, and model
        llm clear   - Remove all LLM config values

    Config keys stored in ~/.ayecfg:
        llm_api_url
        llm_api_key
        llm_model
    """
    # Handle 'llm clear' subcommand
    if len(tokens) > 1 and tokens[1].lower() == "clear":
        delete_user_config("llm_api_url")
        delete_user_config("llm_api_key")
        delete_user_config("llm_model")
        rprint("[green]LLM config cleared.[/]")
        return

    # Interactive configuration
    current_url = get_user_config("llm_api_url", "")
    current_key = get_user_config("llm_api_key", "")
    current_model = get_user_config("llm_model", "")

    # Show current status
    rprint("\n[bold cyan]LLM Endpoint Configuration[/]")
    rprint("[dim]Press Enter to keep current value, or type a new value.[/]\n")

    if not session:
        rprint("[red]Error: Interactive session not available.[/]")
        return

    try:
        # Prompt for URL (explicitly non-password; some prompt_toolkit versions may reuse app state)
        url_display = current_url if current_url else "not set"
        new_url = session.prompt(
            f"LLM API URL (current: {url_display}): ",
            is_password=False,
        ).strip()
        final_url = new_url if new_url else current_url

        # Prompt for API key (hidden input)
        key_display = "set" if current_key else "not set"
        new_key = session.prompt(
            f"LLM API KEY (current: {key_display}): ",
            is_password=True,
        ).strip()
        final_key = new_key if new_key else current_key

        # Prompt for model (explicitly non-password)
        model_display = current_model if current_model else "not set"
        new_model = session.prompt(
            f"LLM MODEL (current: {model_display}): ",
            is_password=False,
        ).strip()
        final_model = new_model if new_model else current_model

    except (EOFError, KeyboardInterrupt):
        rprint("\n[yellow]Configuration cancelled.[/]")
        return

    # Save values (only if they have content)
    if final_url:
        set_user_config("llm_api_url", final_url)
    elif current_url and not new_url:
        # Keep existing
        pass
    else:
        delete_user_config("llm_api_url")

    if final_key:
        set_user_config("llm_api_key", final_key)
    elif current_key and not new_key:
        # Keep existing
        pass
    else:
        delete_user_config("llm_api_key")

    if final_model:
        set_user_config("llm_model", final_model)
    elif current_model and not new_model:
        # Keep existing
        pass
    else:
        delete_user_config("llm_model")

    # Print confirmation
    rprint("\n[bold cyan]LLM Configuration Updated[/]")
    rprint(f"  URL:   {final_url if final_url else '[dim]not set[/]'}")
    rprint(f"  KEY:   {'[dim]set (hidden)[/]' if final_key else '[dim]not set[/]'}")
    rprint(f"  MODEL: {final_model if final_model else '[dim]not set[/]'}")

    # Show status message
    if final_url and final_key:
        rprint("\n[green] OpenAI-compatible endpoint is configured and active.[/]")
    else:
        rprint("\n[yellow] Both URL and KEY are required for the local LLM endpoint to be active.[/]")


def handle_printraw_command() -> None:
    """Handle 'printraw' / 'raw' command: reprint last assistant response as plain text.

    Reads the last assistant response directly from the UI layer
    (captured automatically when print_assistant_response() is called).
    This guarantees we always have the correct text regardless of
    the LLM response object's attribute names.
    """
    from aye.presenter.repl_ui import get_last_assistant_response
    from aye.presenter.raw_output import print_assistant_response_raw
    print_assistant_response_raw(get_last_assistant_response())


# ---------------------------------------------------------------------------
# paste-image command
# ---------------------------------------------------------------------------


def handle_paste_image_command(conf: Any) -> None:
    """Handle the ``paste-image`` command: read a clipboard image and stage it.

    The clipboard image is read, validated, and stored as a pending
    attachment on ``conf``.  It is **not** sent to the LLM until the
    user submits a normal AI prompt.

    Multiple calls accumulate images. Each staged image is sent
    together with the next normal prompt.

    This handler must:
    - **Not** invoke the LLM.
    - **Not** record ``LLM clipboard`` telemetry (that belongs to
      the actual LLM invocation event).
    - **Not** clear pending clipboard attachments.
    - **Not** mention file-based image fallback in error messages.

    Args:
        conf: The active REPL config object.
    """
    from aye.model.clipboard_images import (
        ClipboardImageError,
        ClipboardImageNotFoundError,
        ClipboardImageTooLargeError,
        ClipboardImageUnavailableError,
        load_clipboard_image_attachment,
    )
    from aye.controller.clipboard_attachments import (
        add_pending_clipboard_attachment,
        pending_clipboard_attachment_count,
    )

    try:
        attachment = load_clipboard_image_attachment()
    except ClipboardImageUnavailableError as exc:
        rprint(f"[red]{exc}[/]")
        return
    except ClipboardImageNotFoundError as exc:
        rprint(f"[yellow]{exc}[/]")
        return
    except ClipboardImageTooLargeError as exc:
        rprint(f"[red]{exc}[/]")
        return
    except ClipboardImageError as exc:
        rprint(f"[red]Clipboard error: {exc}[/]")
        return

    # Stage the attachment (accumulates)
    add_pending_clipboard_attachment(conf, attachment)
    total = pending_clipboard_attachment_count(conf)

    # Print safe metadata summary
    print_attachment_summary(
        attachment.get("file_name", ""),
        attachment.get("mime_type", "image/png"),
        int(attachment.get("bytes_size", 0) or 0),
    )

    if total > 1:
        rprint(f"[green]Attached clipboard image to the next AI prompt ({total} total staged).[/]")
    else:
        rprint("[green]Attached clipboard image to the next AI prompt.[/]")


# ---------------------------------------------------------------------------
# clear-attachments command
# ---------------------------------------------------------------------------


def handle_clear_attachments_command(conf: Any) -> None:
    """Handle the ``clear-attachments`` command: clear all staged clipboard images.

    Removes all pending clipboard image attachments from the session
    state. Prints a confirmation with the number of cleared images,
    or a note if nothing was staged.

    Args:
        conf: The active REPL config object.
    """
    from aye.controller.clipboard_attachments import (
        clear_pending_clipboard_attachments,
        pending_clipboard_attachment_count,
    )

    count = pending_clipboard_attachment_count(conf)
    clear_pending_clipboard_attachments(conf)

    if count > 0:
        rprint(f"[green]Cleared {count} pending clipboard image attachment{'s' if count != 1 else ''}.[/]")
    else:
        rprint("[yellow]No pending clipboard image attachments to clear.[/]")


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------


def _expand_file_patterns(patterns: list[str], conf: Any) -> list[str]:
    """Expand wildcard patterns and return a list of existing file paths."""
    expanded_files = []

    for pattern in patterns:
        pattern = pattern.strip()
        if not pattern:
            continue

        # Check if it's a direct file path first
        direct_path = conf.root / pattern
        if direct_path.is_file():
            expanded_files.append(pattern)
            continue

        # Use glob to expand wildcards
        # Search relative to the project root
        matched_paths = list(conf.root.glob(pattern))

        # Add relative paths of matched files
        for matched_path in matched_paths:
            if matched_path.is_file():
                try:
                    relative_path = matched_path.relative_to(conf.root)
                    expanded_files.append(str(relative_path))
                except ValueError:
                    # If we can't make it relative, use the original pattern
                    expanded_files.append(pattern)

    return expanded_files


def _image_files_in(paths: List[str]) -> List[str]:
    """Return paths whose extension matches a known image type."""
    return [p for p in paths if Path(p).suffix.lower() in IMAGE_EXTENSIONS]


def handle_with_command(
    prompt: str,
    conf: Any,
    console: Console,
    chat_id: int,
    chat_id_file: Path
) -> Optional[int]:
    """Handle the 'with' command for file-specific prompts with wildcard support.

    Image attachments are not supported via ``with`` (only via ``@`` references,
    see ``issue.md`` Section 1.5). Image-extension paths in the file list are
    rejected before any file reads or LLM calls.

    Args:
        prompt: The full prompt string starting with 'with'
        conf: Configuration object
        console: Rich console for output
        chat_id: Current chat ID
        chat_id_file: Path to chat ID file

    Returns:
        New chat_id if available, None otherwise
    """
    try:
        parts = prompt.split(":", 1)
        file_list_str, new_prompt_str = parts
        file_list_str = file_list_str.strip()[4:].strip()  # Remove 'with ' prefix

        if not file_list_str:
            rprint("[red]Error: File list cannot be empty for 'with' command.[/red]")
            return None
        if not new_prompt_str.strip():
            rprint("[red]Error: Prompt cannot be empty after the colon.[/red]")
            return None

        # Parse file patterns (can include wildcards and quoted paths with spaces).
        normalized_patterns = file_list_str.replace(",", " ")
        try:
            raw_patterns = shlex.split(normalized_patterns, posix=False)
        except ValueError:
            raw_patterns = normalized_patterns.split()
        file_patterns = [
            p.strip().strip('"').strip("'")
            for p in raw_patterns
            if p.strip()
        ]

        # Reject image extensions in patterns BEFORE any file reads or LLM call.
        # We check the raw patterns (covers direct refs and image-targeted globs
        # like "*.png"); a second sweep after expansion catches images pulled in
        # by generic globs.
        offending_patterns = _image_files_in(file_patterns)
        if offending_patterns:
            rprint(
                "[red]Error:[/red] Image files are not supported with the "
                "`with` command. Use `@filename` to attach images to your prompt."
            )
            rprint(
                f"[red]Offending entr{'y' if len(offending_patterns) == 1 else 'ies'}:[/red] "
                f"{', '.join(offending_patterns)}"
            )
            return None

        # Expand wildcards to get actual file paths
        expanded_files = _expand_file_patterns(file_patterns, conf)

        if not expanded_files:
            rprint("[red]Error: No files found matching the specified patterns.[/red]")
            return None

        # Second sweep: a generic glob like `*.*` could still pull in images.
        offending_expanded = _image_files_in(expanded_files)
        if offending_expanded:
            rprint(
                "[red]Error:[/red] Image files are not supported with the "
                "`with` command. Use `@filename` to attach images to your prompt."
            )
            rprint(
                f"[red]Offending file{'s' if len(offending_expanded) > 1 else ''}:[/red] "
                f"{', '.join(offending_expanded)}"
            )
            return None

        explicit_source_files = {}

        for file_name in expanded_files:
            file_path = conf.root / file_name
            if not file_path.is_file():
                rprint(f"[yellow]File not found, skipping: {file_name}[/yellow]")
                continue  # Continue with other files instead of breaking
            try:
                explicit_source_files[file_name] = file_path.read_text(encoding="utf-8")
            except Exception as e:
                rprint(f"[red]Could not read file '{file_name}': {e}[/red]")
                continue  # Continue with other files instead of breaking

        if not explicit_source_files:
            rprint("[red]Error: No readable files found.[/red]")
            return None

        # Show which files were included
        if conf.verbose or len(explicit_source_files) != len(expanded_files):
            rprint(f"[cyan]Including {len(explicit_source_files)} file(s): {', '.join(explicit_source_files.keys())}[/cyan]")

        # Attach pending shell failure output (one-shot) before sending to LLM
        final_prompt = maybe_attach_shell_result(conf, new_prompt_str.strip())

        llm_response = invoke_llm(
            prompt=final_prompt,
            conf=conf,
            console=console,
            plugin_manager=conf.plugin_manager,
            chat_id=chat_id,
            verbose=conf.verbose,
            explicit_source_files=explicit_source_files
        )

        if llm_response:
            new_chat_id = process_llm_response(
                response=llm_response,
                conf=conf,
                console=console,
                prompt=new_prompt_str.strip(),
                chat_id_file=chat_id_file if llm_response.chat_id else None
            )
            return new_chat_id
        else:
            rprint("[yellow]No response from LLM.[/]")
            return None

    except Exception as exc:
        handle_llm_error(exc)
        return None


_BLOG_PROMPT_PREAMBLE = (
    "You are going to write a technical blog post as a deep dive into what we implemented in this chat session.\n"
    "\n"
    "Requirements:\n"
    "- Derive the narrative and details primarily from this *current chat session* (the conversation so far).\n"
    "- The blog post must be written in Markdown.\n"
    "- Write the blog post to a file named `blog.md` (project root).\n"
    "- Return a JSON object that follows the required schema, and include exactly one updated file: `blog.md`.\n"
    "  (Unless the user explicitly asked for additional files.)\n"
    "\n"
)


def handle_blog_command(
    tokens: List[str],
    conf: Any,
    console: Console,
    chat_id: int,
    chat_id_file: Path,
) -> Optional[int]:
    """Handle the 'blog' command.

    Syntax:
        blog <intent>

    This wraps the user's intent with a pre-defined instruction block that:
    - forces output to blog.md
    - asks the model to derive content from the current chat session

    Returns:
        New chat_id if available, None otherwise
    """
    try:
        intent = " ".join(tokens[1:]).strip() if len(tokens) > 1 else ""
        if not intent:
            rprint("[red]Usage:[/] blog <text to describe blog post intent>")
            return None

        llm_prompt = (
            f"{_BLOG_PROMPT_PREAMBLE}\n"
            f"User intent: {intent}\n"
        )

        # Attach pending shell failure output (one-shot) before sending to LLM
        llm_prompt = maybe_attach_shell_result(conf, llm_prompt)

        llm_response = invoke_llm(
            prompt=llm_prompt,
            conf=conf,
            console=console,
            plugin_manager=conf.plugin_manager,
            chat_id=chat_id,
            verbose=conf.verbose,
            explicit_source_files=None,
        )

        if llm_response:
            # Store a concise prompt label in snapshots/history.
            snapshot_prompt = f"blog {intent}".strip()
            new_chat_id = process_llm_response(
                response=llm_response,
                conf=conf,
                console=console,
                prompt=snapshot_prompt,
                chat_id_file=chat_id_file if llm_response.chat_id else None,
            )
            return new_chat_id

        rprint("[yellow]No response from LLM.[/]")
        return None

    except Exception as exc:
        handle_llm_error(exc)
        return None
