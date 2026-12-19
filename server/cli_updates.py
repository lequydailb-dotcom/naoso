"""Version report for the two plan CLIs shown on the Models page.

Each time the Models page opens it calls `GET /cli/updates`. For Claude Code and for Codex the reply
tells the page what version is installed, what npm tags as `latest`, whether this card is allowed to
run an update, and where the auto-update switch stands. If the switch is on and npm is ahead, that
same page-open check kicks off the update on the server in the background, so a fresh model shows up
as soon as the owner goes looking instead of waiting for the next daily pass.

`auto_due` is the brake that stops this from repeating: a single attempt per release, and a cool-down
of several minutes between attempts."""

import time

import claude_cli as cli_finder
import claude_update as claude_updater
import codex_update as codex_updater
import deploy_info as deployment
import npm_latest as npm_registry

RECENT_TRY_S = 600


def newer(installed: str, latest: str) -> bool:
    """True when npm offers something above what is installed; a blank on either side counts as no."""
    if installed and latest:
        return bool(claude_updater.older_than(installed, latest))
    return False


def auto_due(info: dict, state: dict, now: float | None = None) -> bool:
    """Decide whether opening the page should start an update of this CLI right now.

    Every condition must hold: the switch is on, the card may update, npm is ahead, the previous
    attempt is older than the cool-down, and that attempt was not already chasing this same release.
    The last rule matters because `claude update` on the stable channel can trail npm's `latest`, and a
    machine without write access fails each time; one attempt per release covers both cases.
    """
    current = time.time() if now is None else now
    ready = info.get('auto') and info.get('can_update') and info.get('newer')
    cooled_down = bool(ready) and current - float(state.get('ts') or 0) >= RECENT_TRY_S
    target = state.get('for_latest')
    already_tried = bool(target) and target == info.get('latest')
    return cooled_down and not already_tried


def claude_info(fresh: bool = False) -> dict:
    binary = cli_finder.find_claude_cli()
    in_docker = deployment.deploy_mode() == 'docker'
    if binary:
        have = claude_updater.cli_version(binary)
        npm_tag = npm_registry.latest(claude_updater.NPM_PACKAGE, fresh=fresh)
    else:
        have, npm_tag = '', ''
    report = {
        'found': bool(binary),
        'installed': have,
        'latest': npm_tag,
        'newer': newer(have, npm_tag),
        'can_update': bool(binary) and not in_docker,
        'docker': in_docker,
    }
    report['auto'] = claude_updater.bat()
    report['auto_env_off'] = claude_updater.env_off()
    report['last'] = claude_updater.doc_trang_thai()
    return report


def codex_info(fresh: bool = False) -> dict:
    binary = cli_finder.find_codex_cli()
    if binary:
        have = codex_updater.installed_version(binary)
        npm_tag = codex_updater.latest(fresh=fresh)
    else:
        have, npm_tag = '', ''
    report = {
        'found': bool(binary),
        'installed': have,
        'latest': npm_tag,
        'newer': newer(have, npm_tag),
        'can_update': bool(binary),
        'docker': deployment.deploy_mode() == 'docker',
    }
    report['auto'] = codex_updater.enabled()
    report['auto_env_off'] = codex_updater.env_off()
    report['manual'] = codex_updater.manual_command(binary) if binary else ''
    report['last'] = codex_updater.read_state()
    return report
