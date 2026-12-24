# SPDX-License-Identifier: GPL-3.0-only
"""Hardware video decode profiles, yt-dlp format selection/fallbacks, managed yt-dlp updates, and installer contracts."""

import json
import subprocess
import threading
import tomllib
import pytest
from relaytv_app.config import runtime_config
from relaytv_app import container_entrypoint
from relaytv_app import resolver
from relaytv_app import ytdlp_format_policy
from smoke_support import ROOT_DIR
from smoke_support import _patch_resolver_ytdlp_env
from smoke_support import _update_env

pytestmark = pytest.mark.native


def test_release_compose_uses_published_image_without_source_build() -> None:
    text = (ROOT_DIR / "docker-compose.release.yml").read_text()

    assert 'image: "${RELAYTV_IMAGE_REF:-ghcr.io/mcgeezy/relaytv:latest}"' in text
    assert "build:" not in text
    assert "context: ./app" not in text
    assert "./data:/data" in text
    assert "XDG_SESSION_TYPE=${RELAYTV_HOST_SESSION_TYPE:-${XDG_SESSION_TYPE-}}" in text
    assert "RELAYTV_HOST_SESSION_TYPE=${RELAYTV_HOST_SESSION_TYPE:-${XDG_SESSION_TYPE-}}" in text


def test_root_bootstrap_installer_downloads_release_bundle() -> None:
    text = (ROOT_DIR / "install.sh").read_text()

    assert "docker-compose.release.yml" in text
    assert "scripts/install.sh" in text
    assert "scripts/doctor.sh" in text
    assert "docker compose pull" in text
    assert "docker compose up -d" in text
    assert "RELAYTV_CEC_ENABLED" in text
    assert "--enable-cec" in text
    assert 'RELAYTV_CEC_ENABLED="$CEC_CHOICE"' in text
    assert 'RELAYTV_INSTALL_YES="$ASSUME_YES"' in text
    assert "detect_cec_devices" not in text
    assert "prompt_enable_cec" not in text
    assert "--force" in text
    assert 'INSTALL_DIR="$(default_install_dir)"' in text
    assert "confirm_current_directory_install" in text
    assert "RelayTV will be installed in the current directory" in text


def test_install_scripts_have_valid_bash_syntax() -> None:
    subprocess.run(["bash", "-n", str(ROOT_DIR / "install.sh")], check=True)
    subprocess.run(["bash", "-n", str(ROOT_DIR / "scripts/install.sh")], check=True)


def test_repo_installer_persists_detected_host_session_type_for_ssh_installs() -> None:
    text = (ROOT_DIR / "scripts/install.sh").read_text()
    compose = (ROOT_DIR / "docker-compose.yml").read_text()

    assert 'emit_env_line "RELAYTV_HOST_SESSION_TYPE" "${XDG_SESSION_TYPE_VAL}"' in text
    assert 'emit_env_line "RELAYTV_HOST_PROFILE" "${HOST_PROFILE}"' in text
    assert "XDG_SESSION_TYPE=${RELAYTV_HOST_SESSION_TYPE:-${XDG_SESSION_TYPE-}}" in compose
    assert "RELAYTV_HOST_SESSION_TYPE=${RELAYTV_HOST_SESSION_TYPE:-${XDG_SESSION_TYPE-}}" in compose


def test_installer_leaves_app_policy_defaults_to_entrypoint() -> None:
    text = (ROOT_DIR / "scripts/install.sh").read_text()
    compose = (ROOT_DIR / "docker-compose.yml").read_text()

    assert 'QT_RUNTIME_MODE_FROM_ENV="0"' in text
    assert 'QT_SHELL_MPV_ARGS_FROM_ENV="0"' in text
    assert '[ "${RELAYTV_QT_RUNTIME_MODE+x}" = "x" ]' in text
    assert '[ "${RELAYTV_QT_SHELL_MPV_ARGS+x}" = "x" ]' in text
    assert 'if [ "$MODE" = "drm-qt" ] || [ "${QT_RUNTIME_MODE_FROM_ENV}" = "1" ]' in text
    assert '[ "${QT_RUNTIME_MODE_VAL}" != "auto" ]' not in text
    assert 'if [ "${QT_SHELL_MPV_ARGS_FROM_ENV}" = "1" ]' in text
    assert (
        'if [ "${QT_SHELL_MPV_ARGS_FROM_ENV}" = "1" ] && [ -n "${QT_SHELL_MPV_ARGS_VAL}" ]'
        not in text
    )
    assert "RELAYTV_PLAYER_BACKEND=${RELAYTV_PLAYER_BACKEND:-qt}" not in compose
    assert "RELAYTV_QT_RUNTIME_MODE=${RELAYTV_QT_RUNTIME_MODE:-auto}" not in compose
    assert "RELAYTV_HEADLESS_REMOTE_ENABLED=${RELAYTV_HEADLESS_REMOTE_ENABLED:-0}" not in compose
    assert "RELAYTV_YTDLP_AUTO_UPDATE=${RELAYTV_YTDLP_AUTO_UPDATE:-0}" not in compose


def test_entrypoint_fills_runtime_policy_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container_entrypoint, "_host_profile", lambda env: "raspi")
    monkeypatch.setattr(container_entrypoint, "_has_dri", lambda: True)
    env = {
        "RELAYTV_MODE": "wayland",
        "QT_QPA_PLATFORM": "xcb",
    }

    container_entrypoint._normalize_runtime_defaults(env)

    assert env["RELAYTV_QT_RUNTIME_MODE"] == "embed"
    assert env["RELAYTV_QT_SHELL_MPV_ARGS"] == "--gpu-api=opengl --opengl-es=yes"


def test_entrypoint_skips_pi_mpv_args_without_dri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container_entrypoint, "_host_profile", lambda env: "raspi")
    monkeypatch.setattr(container_entrypoint, "_has_dri", lambda: False)
    env = {
        "RELAYTV_MODE": "wayland",
        "QT_QPA_PLATFORM": "xcb",
    }

    container_entrypoint._normalize_runtime_defaults(env)

    assert env["RELAYTV_QT_RUNTIME_MODE"] == "embed"
    assert "RELAYTV_QT_SHELL_MPV_ARGS" not in env


def test_entrypoint_preserves_explicit_pi_mpv_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container_entrypoint, "_host_profile", lambda env: "raspi")
    monkeypatch.setattr(container_entrypoint, "_has_dri", lambda: True)
    env = {
        "RELAYTV_MODE": "wayland",
        "QT_QPA_PLATFORM": "xcb",
        "RELAYTV_QT_SHELL_MPV_ARGS": "",
    }

    container_entrypoint._normalize_runtime_defaults(env)

    assert env["RELAYTV_QT_SHELL_MPV_ARGS"] == ""


def test_repo_installer_generates_host_device_override_for_cec() -> None:
    text = (ROOT_DIR / "scripts/install.sh").read_text()

    assert "RELAYTV_CEC_ENABLED" in text
    assert "RELAYTV_CEC_MONITOR" in text
    assert "RELAYTV_CEC" in text
    assert "Optional HDMI-CEC control" in text
    assert "detect_cec_device_nodes" in text
    assert "resolve_cec_enabled" in text
    assert "HDMI-CEC hardware was detected" in text
    assert "Enable HDMI-CEC passthrough? [y/N]" in text
    assert 'CEC_ENABLED_VAL="${RELAYTV_CEC_ENABLED:-auto}"' in text
    assert text.index('if [ "$requested" = "1" ]') < text.index('if [ -z "$summary" ]')
    assert "host-device-overrides" in text
    assert "/dev/cec*" in text
    assert "cec-client -l" in text
    assert "/dev/(cec[0-9]+|ttyACM[0-9]+)" in text
    assert "detect_cec_device_group_ids" in text
    assert "group_add:" in text
    assert "sort -u" in text


def test_image_bundles_pinned_deno_js_runtime() -> None:
    # Deno is yt-dlp's only default-enabled JS runtime for YouTube challenge
    # solving; shipping it covers every yt-dlp invocation (including mpv's
    # ytdl hook) without per-call flags. Pin the version and verify sha256 so
    # the image stays traceable; 32-bit ARM keeps the node fallback.
    dockerfile = (ROOT_DIR / "app/Dockerfile").read_text()
    compose = (ROOT_DIR / "docker-compose.yml").read_text()
    install_doc = (ROOT_DIR / "docs/INSTALL.md").read_text()

    assert "ARG RELAYTV_INSTALL_DENO=1" in dockerfile
    assert "ARG RELAYTV_DENO_VERSION=" in dockerfile
    assert dockerfile.count('deno_sha256="') == 2
    assert "sha256sum -c -" in dockerfile
    assert "deno-${deno_target}.zip" in dockerfile
    assert "RELAYTV_INSTALL_DENO: ${RELAYTV_INSTALL_DENO:-1}" in compose
    assert "RELAYTV_INSTALL_DENO=1" in install_doc


def test_rumble_browser_impersonation_dependency_is_bundled_and_declared() -> None:
    dockerfile = (ROOT_DIR / "app/Dockerfile").read_text()
    pyproject = (ROOT_DIR / "pyproject.toml").read_text()
    notices = (ROOT_DIR / "THIRD_PARTY_LICENSES.md").read_text()

    requirement = "yt-dlp[default,curl-cffi]"
    assert requirement in dockerfile
    assert requirement in pyproject
    assert "`curl-cffi`" in notices
    assert "opentelemetry-api<1.46" in dockerfile
    assert "opentelemetry-api<1.46" in pyproject


def test_compose_device_passthrough_lives_in_generated_override() -> None:
    # A device mapped in the base compose that the host lacks makes compose
    # refuse to create the container, and overrides can add devices but never
    # remove them — so the base files must map none and the installer probes
    # existence for each node it writes into the override.
    compose = (ROOT_DIR / "docker-compose.yml").read_text()
    release = (ROOT_DIR / "docker-compose.release.yml").read_text()
    installer = (ROOT_DIR / "scripts/install.sh").read_text()

    assert "devices:" not in compose
    assert "devices:" not in release
    assert 'CORE_DEVICE_NODES="/dev/snd /dev/dri"' in installer
    assert "for node in $CORE_DEVICE_NODES" in installer
    assert "/dev/dri (GPU/KMS) not found" in installer
    assert "/dev/snd not found" in installer


def test_yt_dlp_update_interval_gate_and_force(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import time as _time

    pip_calls: list[object] = []
    state_file = tmp_path / "update.json"
    # Record the channel too: without it the state reads as a stable-era check,
    # and the channel-switch guard would force a run before the interval.
    state_file.write_text(
        json.dumps({"last_check_ts": _time.time(), "channel": "nightly"}), encoding="utf-8"
    )
    env = {
        "RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE": str(state_file),
        "RELAYTV_YTDLP_AUTO_UPDATE_INTERVAL_HOURS": "24",
        "RELAYTV_YTDLP_UPDATE_DIR": str(tmp_path / "ytdlp"),
    }
    monkeypatch.setattr(
        container_entrypoint,
        "_yt_dlp_version",
        lambda env, *, path=None, user_site=True: "2026.01.01",
    )
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "run",
        lambda *args, **kwargs: (
            pip_calls.append(args) or subprocess.CompletedProcess(args, 0, "", "")
        ),
    )

    assert container_entrypoint.run_yt_dlp_update(env) is False
    assert pip_calls == []

    assert container_entrypoint.run_yt_dlp_update(env, force=True) is True
    assert len(pip_calls) == 1
    assert json.loads(state_file.read_text(encoding="utf-8"))["ok"] is True


def test_ytdlp_update_worker_gates_on_runtime_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    from relaytv_app import ytdlp_update

    runtime_config.set_value("RELAYTV_YTDLP_AUTO_UPDATE", "1")
    assert ytdlp_update.enabled() is True
    runtime_config.set_value("RELAYTV_YTDLP_AUTO_UPDATE", "0")
    assert ytdlp_update.enabled() is False

    delegated: list[bool] = []
    monkeypatch.setattr(
        ytdlp_update.container_entrypoint,
        "run_yt_dlp_update",
        lambda env, *, force=False: delegated.append(force) or True,
    )
    assert ytdlp_update.run_update_check(force=True) is True
    assert delegated == [True]


def test_repo_installer_maps_only_existing_pi_video_nodes() -> None:
    # Pi 5 has no bcm2835-codec, so /dev/video10..13 do not exist there and an
    # unconditional device mapping makes docker compose fail to create the
    # container. The installer must probe node existence for both the default
    # and the generated override.
    text = (ROOT_DIR / "scripts/install.sh").read_text()

    assert "PI_VIDEO_DECODE_NODES=" in text
    assert "detect_pi_video_default" in text
    assert '[ -e "$node" ] || continue' in text
    assert '- /dev/video10:/dev/video10"' not in text
    assert text.count("for node in $PI_VIDEO_DECODE_NODES") >= 2


def test_repo_installer_generates_nvidia_passthrough_when_supported() -> None:
    text = (ROOT_DIR / "scripts/install.sh").read_text()
    install_doc = (ROOT_DIR / "docs/INSTALL.md").read_text()

    assert "detect_nvidia_device" in text
    assert "detect_nvidia_docker_toolkit" in text
    assert "NVIDIA_PASSTHROUGH_ENABLED" in text
    assert "gpus: all" in text
    assert "NVIDIA_VISIBLE_DEVICES=all" in text
    assert "NVIDIA_DRIVER_CAPABILITIES=compute,video,graphics,utility" in text
    assert "NVIDIA decoder passthrough disabled" in text
    assert "NVIDIA Container Toolkit for Docker" in text
    assert "nvidia-smi" in text
    assert "enable NVIDIA CDI" in text
    assert "Container Toolkit" in install_doc


def test_repo_installer_does_not_print_runtime_test_next_steps() -> None:
    text = (ROOT_DIR / "scripts/install.sh").read_text()

    assert 'say "Next:"' not in text
    assert "host-ops.sh up --" not in text
    assert "host-ops.sh soak" not in text
    assert "host-ops.sh native-ready" not in text


def test_release_image_traceability_metadata_is_documented() -> None:
    dockerfile = (ROOT_DIR / "app/Dockerfile").read_text()
    compose = (ROOT_DIR / "docker-compose.yml").read_text()
    workflow = (ROOT_DIR / ".github/workflows/ci.yml").read_text()
    release_doc = (ROOT_DIR / "docs/RELEASE.md").read_text()
    pyproject = (ROOT_DIR / "pyproject.toml").read_text()

    assert "python:3.13-slim@sha256:" in dockerfile
    assert 'org.opencontainers.image.source="${RELAYTV_IMAGE_SOURCE}"' in dockerfile
    assert 'org.opencontainers.image.revision="${RELAYTV_IMAGE_REVISION}"' in dockerfile
    assert 'org.opencontainers.image.licenses="GPL-3.0-only"' in dockerfile
    assert 'ENV RELAYTV_IMAGE_SOURCE="${RELAYTV_IMAGE_SOURCE}"' in dockerfile
    assert 'RELAYTV_IMAGE_VERSION="${RELAYTV_IMAGE_VERSION}"' in dockerfile
    assert (
        "COPY LICENSE COPYING THIRD_PARTY_LICENSES.md ASSETS.md /usr/share/doc/relaytv/"
        in dockerfile
    )
    assert "context: ." in compose
    assert "dockerfile: app/Dockerfile" in compose
    assert "context: ." in workflow
    assert "file: ./app/Dockerfile" in workflow
    assert "RELAYTV_IMAGE_REVISION=${{ github.sha }}" in workflow
    assert "RELAYTV_YTDLP_AUTO_UPDATE=0" in release_doc
    assert "GPL-3.0-only" in pyproject


def test_release_please_automation_is_configured() -> None:
    config = (ROOT_DIR / "release-please-config.json").read_text()
    manifest = (ROOT_DIR / ".release-please-manifest.json").read_text()
    pyproject = (ROOT_DIR / "pyproject.toml").read_text()
    workflow = (ROOT_DIR / ".github/workflows/release-please.yml").read_text()
    pr_title = (ROOT_DIR / ".github/workflows/pr-title.yml").read_text()
    pr_template = (ROOT_DIR / ".github/pull_request_template.md").read_text()
    agents = (ROOT_DIR / "AGENTS.md").read_text()
    changelog = (ROOT_DIR / "CHANGELOG.md").read_text()
    release_doc = (ROOT_DIR / "docs/RELEASE.md").read_text()

    assert '"release-type": "python"' in config
    assert '"package-name": "relaytv"' in config
    assert '"bootstrap-sha": "0c270faaccf1361416538a6230758b6bbe69bc17"' in config
    assert '"draft": true' in config
    assert '"force-tag-creation": true' in config
    assert json.loads(manifest)["."] == tomllib.loads(pyproject)["project"]["version"]
    assert "googleapis/release-please-action@v4" in workflow
    assert "contents: write" in workflow
    assert "pull-requests: write" in workflow
    assert "packages: write" in workflow
    assert "token: ${{ secrets.GITHUB_TOKEN }}" in workflow
    assert "RELEASE_PLEASE_TOKEN" not in workflow
    assert (
        "ghcr.io/${{ github.repository }}:${{ needs.release-please.outputs.tag_name }}" in workflow
    )
    assert "Publish GitHub Release after image push" in workflow
    assert (
        'gh release edit "${{ needs.release-please.outputs.tag_name }}" --draft=false' in workflow
    )
    assert workflow.index("Publish release Docker image") < workflow.index(
        "Publish GitHub Release after image push"
    )
    assert "Conventional Commit PR title" in pr_title
    assert "User impact:" in pr_template
    assert "Operator/deployment impact:" in pr_template
    assert "Release Please owns version bumps" in agents
    assert "Release notes are maintained by Release Please." in changelog
    assert "Automated Release Flow" in release_doc
    assert "built-in `GITHUB_TOKEN`" in release_doc
    assert "Only after the image push succeeds" in release_doc


def test_generic_arm_ytdlp_defaults_prefer_1080p_non_av1_without_progressive_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "YTDLP_FORMAT",
        "YTDLP_FORMAT_YOUTUBE",
        "YTDLP_FORMAT_RUMBLE",
        "RELAYTV_PI_GENERATION",
        "RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT",
        "RELAYTV_YOUTUBE_PROGRESSIVE_FIRST",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("relaytv_app.ytdlp_format_policy.platform.machine", lambda: "aarch64")
    profile = {"decode_profile": "arm_safe", "display_cap_height": 1080, "av1_allowed": False}

    youtube_fmt = ytdlp_format_policy.effective_ytdlp_format(
        {}, provider="youtube", profile=profile
    )
    rumble_fmt = ytdlp_format_policy.effective_ytdlp_format({}, provider="rumble", profile=profile)

    assert (
        youtube_fmt
        == "bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/best[vcodec!*=av01][height<=1080]/best"
    )
    assert (
        rumble_fmt
        == "best*[height<=1080][fps<=60]/best*[height<=1080]/best[height<=1080][fps<=60]/best"
    )
    assert ytdlp_format_policy.youtube_progressive_startup_enabled(profile) is False


@pytest.mark.parametrize("profile", [{}, None, {"decode_profile": "unknown"}])
def test_youtube_progressive_startup_candidates_edge_cases(profile: dict | None) -> None:
    candidates = ytdlp_format_policy.youtube_progressive_startup_candidates({}, profile=profile)
    assert candidates == [
        "best*[height<=1080][fps<=30][vcodec!=none][acodec!=none][vcodec^=avc1]/best*[height<=1080][fps<=30][vcodec!=none][acodec!=none]/best[height<=1080]/best",
        "best*[height<=1080][vcodec!=none][acodec!=none]/best[height<=1080]/best",
        "best[height<=1080]/best",
    ]


def test_generic_arm_ytdlp_safe_selector_remains_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_PI_GENERATION", raising=False)
    for key in ("YTDLP_FORMAT", "YTDLP_FORMAT_YOUTUBE", "RELAYTV_YOUTUBE_PROGRESSIVE_FIRST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", "1")
    monkeypatch.setattr("relaytv_app.ytdlp_format_policy.platform.machine", lambda: "aarch64")
    profile = {"decode_profile": "arm_safe", "display_cap_height": 1080, "av1_allowed": False}

    fmt = ytdlp_format_policy.effective_ytdlp_format({}, provider="youtube", profile=profile)

    assert (
        fmt
        == "best[height<=1080][fps<=30][vcodec^=avc1]/best[height<=1080][fps<=30]/best[height<=1080]/best"
    )


def test_generic_arm_youtube_resolver_does_not_fall_back_to_auto_when_av1_disallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    class Proc:
        returncode = 0
        stdout = "https://video.example/stream.mp4\nhttps://audio.example/stream.m4a\n"
        stderr = ""

    for key in (
        "YTDLP_FORMAT",
        "YTDLP_FORMAT_YOUTUBE",
        "RELAYTV_PI_GENERATION",
        "RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT",
        "RELAYTV_YOUTUBE_PROGRESSIVE_FIRST",
        "YTDLP_ARGS",
        "RELAYTV_YTDLP_JS_RUNTIME",
        "YTDLP_JS_RUNTIME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("relaytv_app.ytdlp_format_policy.platform.machine", lambda: "aarch64")
    monkeypatch.setattr("relaytv_app.resolver.platform.machine", lambda: "aarch64")
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(
        "relaytv_app.video_profile.get_profile",
        lambda: {"decode_profile": "arm_safe", "display_cap_height": 1080, "av1_allowed": False},
    )
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)

    def fake_run(cmd, check=False, **_kwargs):
        calls.append(list(cmd))
        return Proc()

    monkeypatch.setattr(resolver, "run", fake_run)

    stream, audio = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=abc123")

    assert stream == "https://video.example/stream.mp4"
    assert audio == "https://audio.example/stream.m4a"
    assert calls
    assert "-f" in calls[0]
    assert "vcodec!*=av01" in calls[0][calls[0].index("-f") + 1]


def test_youtube_arm_safe_strategies_prefer_quality_retries_before_plain_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolver, "_preferred_js_runtime_spec", lambda: "deno")

    strategies = resolver._build_youtube_arm_safe_strategies(
        ["yt-dlp", "--cookies", "/data/cookies.txt", "--no-playlist"],
        ["fmt1", "best"],
    )

    # Local bundled yt-dlp-ejs is tried first; remote GitHub EJS is the fallback.
    assert "--cookies" in strategies[0][0]
    assert "--js-runtimes" in strategies[0][0]
    assert "--remote-components" not in strategies[0][0]
    assert strategies[0][1] == ["fmt1", "best"]
    assert "--cookies" in strategies[1][0]
    assert "--remote-components" in strategies[1][0]
    assert strategies[-1][0] == ["yt-dlp", "--no-playlist"]
    assert strategies[-1][1] == ["fmt1", "best"]


def test_youtube_strategies_prefer_quality_retries_before_plain_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolver, "_preferred_js_runtime_spec", lambda: "deno")

    strategies = resolver._build_youtube_strategies(
        ["yt-dlp", "--cookies", "/data/cookies.txt", "--js-runtimes", "deno", "--no-playlist"],
        ["fmt1", "best"],
    )

    assert "--cookies" in strategies[0][0]
    assert "--remote-components" not in strategies[0][0]
    assert strategies[0][1] == ["fmt1", "", "best"]
    assert "--cookies" in strategies[1][0]
    assert "--remote-components" in strategies[1][0]
    assert strategies[1][1] == ["fmt1", "", "best"]
    assert (["yt-dlp", "--no-playlist"], ["fmt1", "best"]) in strategies


def test_youtube_cookie_strategies_do_not_use_android_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolver, "_preferred_js_runtime_spec", lambda: "deno")

    strategies = resolver._build_youtube_strategies(
        ["yt-dlp", "--cookies", "/data/cookies.txt", "--js-runtimes", "deno", "--no-playlist"],
        ["best"],
    )

    assert all("youtube:player_client=android" not in args for args, _candidates in strategies)


def test_resolver_botcheck_error_is_typed_http_400() -> None:
    from fastapi import HTTPException

    assert issubclass(resolver.YouTubeBotCheckError, HTTPException)
    assert resolver._youtube_error_is_botcheck("sign in to confirm you're not a bot")
    assert resolver._categorize_resolver_error("Sign in to confirm you're not a bot") == "botcheck"


def test_resolver_upcoming_error_is_typed_http_400() -> None:
    from fastapi import HTTPException

    assert issubclass(resolver.YouTubeUpcomingError, HTTPException)
    err = "ERROR: [youtube] LOpmhBbWXLQ: Premieres in 22 hours"
    reason = resolver._youtube_error_upcoming_reason(err)
    assert reason == "Premieres in 22 hours"
    assert resolver._categorize_resolver_error(err) == "upcoming_stream"
    live_err = "ERROR: [youtube] 1234: This live event will begin in 3 hours."
    assert (
        resolver._youtube_error_upcoming_reason(live_err) == "This live event will begin in 3 hours"
    )
    assert resolver._categorize_resolver_error(live_err) == "upcoming_stream"
    exc = resolver.YouTubeUpcomingError(
        reason="Premieres in 22 hours", url="https://youtube.com/watch?v=123"
    )
    assert exc.status_code == 400
    assert "Premieres in 22 hours" in exc.detail


def test_resolver_live_default_candidate_does_not_pass_auto_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://www.youtube.com/watch?v=postlive-default"
    _patch_resolver_ytdlp_env(
        monkeypatch,
        "https://segments.example/videoplayback?a=1\npost_live\n",
    )
    monkeypatch.setattr(
        "relaytv_app.video_profile.get_profile",
        lambda: {"decode_profile": "default", "display_cap_height": 1080, "av1_allowed": True},
    )
    monkeypatch.setattr(
        resolver.ytdlp_format_policy, "effective_ytdlp_format", lambda *a, **kw: ""
    )

    result = resolver.resolve_streams_ytdlp(url)

    # An empty candidate means yt-dlp's default selection. Do not translate
    # the resolver telemetry label "auto" into the invalid `--format auto`.
    assert result.ytdl_format == ""


def test_resolver_live_handoff_preserves_cookie_and_challenge_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://www.youtube.com/watch?v=live1"
    calls = _patch_resolver_ytdlp_env(
        monkeypatch,
        "https://segments.example/videoplayback?a=1\nis_live\n",
    )
    monkeypatch.setattr(
        resolver,
        "build_ytdlp_base_args",
        lambda: [
            "yt-dlp",
            "--cookies",
            "/data/cookies.txt",
            "--js-runtimes",
            "deno",
            "--no-playlist",
        ],
    )

    result = resolver.resolve_streams_ytdlp(url)

    assert tuple(result) == (url, None)
    assert result.transport == "mpv_ytdl"
    assert "cookies=/data/cookies.txt" in result.ytdl_raw_options
    assert "js-runtimes=deno" in result.ytdl_raw_options
    assert "remote-components=ejs:github" not in result.ytdl_raw_options
    assert calls


def test_resolver_keeps_resolved_urls_for_vod_youtube(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_resolver_ytdlp_env(
        monkeypatch,
        "https://cdn.example/video.mp4\n"
        "https://cdn.example/audio.m4a\n"
        "relaytv_format_available_at:1234\n"
        "relaytv_available_at:NA\n"
        "not_live\n",
    )

    result = resolver.resolve_streams_ytdlp("https://www.youtube.com/watch?v=vod1")
    stream, audio = result

    assert stream == "https://cdn.example/video.mp4"
    assert audio == "https://cdn.example/audio.m4a"
    assert result.available_at == 1234.0
    assert calls


def test_resolver_rumble_reads_live_status_with_stream_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_resolver_ytdlp_env(
        monkeypatch,
        "https://cdn.example/rumble-video.mp4\n",
    )

    stream, audio = resolver.resolve_streams_ytdlp("https://rumble.com/v1abcd-some-video.html")

    assert stream == "https://cdn.example/rumble-video.mp4"
    assert audio is None
    assert "--impersonate" not in calls[0]
    assert "--print" in calls[0]
    assert "live_status" in calls[0]
    assert "-g" not in calls[0]


def test_rumble_http_403_retries_once_and_preserves_live_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://rumble.com/v1abcd-live-video.html"
    calls: list[list[str]] = []
    responses = [
        subprocess.CompletedProcess(
            [],
            1,
            "",
            "ERROR: Unable to download JSON metadata: HTTP Error 403: Forbidden",
        ),
        subprocess.CompletedProcess(
            [],
            0,
            "https://cdn.example/live.m3u8\nis_live\n",
            "",
        ),
    ]
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr(
        "relaytv_app.video_profile.get_profile",
        lambda: {"display_cap_height": 1080, "av1_allowed": False},
    )
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return responses.pop(0)

    monkeypatch.setattr(resolver, "run", fake_run)

    result = resolver.resolve_streams_ytdlp(url)

    assert len(calls) == 2
    assert "--impersonate" not in calls[0]
    assert calls[1][calls[1].index("--impersonate") + 1] == "chrome"
    assert result.stream == url
    assert result.transport == "mpv_ytdl"
    assert result.live_status == "is_live"
    assert result.ytdl_raw_options.endswith("impersonate=chrome")
    assert "--impersonate" in result.ytdlp_args


def test_rumble_non_403_failure_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr("relaytv_app.video_profile.get_profile", lambda: {})
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        resolver,
        "run",
        lambda cmd, **kwargs: (
            calls.append(list(cmd))
            or subprocess.CompletedProcess(cmd, 1, "", "ERROR: This video is private")
        ),
    )

    with pytest.raises(resolver.HTTPException, match="This video is private"):
        resolver.resolve_streams_ytdlp("https://rumble.com/v1abcd-private.html")

    assert len(calls) == 1


def test_rumble_operator_impersonation_is_not_duplicated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setenv("YTDLP_ARGS", "--impersonate safari")
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr("relaytv_app.video_profile.get_profile", lambda: {})
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        resolver,
        "run",
        lambda cmd, **kwargs: (
            calls.append(list(cmd))
            or subprocess.CompletedProcess(cmd, 1, "", "HTTP Error 403: Forbidden")
        ),
    )

    with pytest.raises(resolver.HTTPException):
        resolver.resolve_streams_ytdlp("https://rumble.com/v1abcd-blocked.html")

    assert len(calls) == 1
    assert calls[0].count("--impersonate") == 1
    assert calls[0][calls[0].index("--impersonate") + 1] == "safari"


@pytest.mark.parametrize(
    ("lookup", "success_stdout", "expected"),
    [
        ("title", "Recovered title\n", "Recovered title"),
        (
            "info",
            '{"title": "Recovered metadata", "live_status": "not_live"}',
            "Recovered metadata",
        ),
    ],
)
def test_rumble_metadata_lookups_share_http_403_fallback(
    monkeypatch: pytest.MonkeyPatch,
    lookup: str,
    success_stdout: str,
    expected: str,
) -> None:
    url = f"https://rumble.com/v1abcd-{lookup}.html"
    calls: list[list[str]] = []
    responses = [
        subprocess.CompletedProcess([], 1, "", "HTTP Error 403: Forbidden"),
        subprocess.CompletedProcess([], 0, success_stdout, ""),
    ]
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        resolver,
        "run",
        lambda cmd, **kwargs: calls.append(list(cmd)) or responses.pop(0),
    )
    resolver._YTDLP_INFO_CACHE.pop(url, None)

    if lookup == "title":
        value = resolver.title_from_ytdlp(url)
    else:
        info = resolver.ytdlp_info(url)
        value = info.get("title") if info else None

    assert value == expected
    assert len(calls) == 2
    assert "--impersonate" not in calls[0]
    assert "--impersonate" in calls[1]


def test_rumble_missing_impersonation_support_is_actionable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        subprocess.CompletedProcess([], 1, "", "HTTP Error 403: Forbidden"),
        subprocess.CompletedProcess(
            [],
            1,
            "",
            'ERROR: Impersonate target "chrome" is not available',
        ),
    ]
    monkeypatch.setattr("relaytv_app.state.get_settings", lambda: {})
    monkeypatch.setattr("relaytv_app.video_profile.get_profile", lambda: {})
    monkeypatch.setattr(resolver.shutil, "which", lambda name: None)
    monkeypatch.setattr(resolver, "run", lambda cmd, **kwargs: responses.pop(0))

    with pytest.raises(resolver.HTTPException, match="curl-cffi"):
        resolver.resolve_streams_ytdlp("https://rumble.com/v1abcd-blocked.html")

    runtime = resolver.get_resolver_runtime_state()
    assert runtime["last_outcome_category"] == "provider_challenge"


# --- yt-dlp update durability ------------------------------------------------
#
# A six-week-old yt-dlp broke YouTube playback: the resolve succeeded, mpv got
# 403 on the stream, and the device went idle ~10s in. The updater had been
# running and reporting success the whole time, because its install landed in
# tmpfs while its state file lived on /data.


def test_update_path_points_at_the_persistent_volume() -> None:
    env = {"PATH": "/usr/local/bin:/usr/bin", "HOME": "/tmp"}
    container_entrypoint._normalize_path_env(env)

    assert env["PYTHONUSERBASE"] == "/data/ytdlp"
    assert env["PATH"].split(":")[0] == "/data/ytdlp/bin"
    # $HOME is /tmp and /tmp is tmpfs; an install there dies on every recreate.
    assert "/tmp/.local/bin" not in env["PATH"]


def test_update_dir_is_configurable() -> None:
    env = {"PATH": "/usr/bin", "RELAYTV_YTDLP_UPDATE_DIR": "/data/custom"}
    container_entrypoint._normalize_path_env(env)
    assert env["PYTHONUSERBASE"] == "/data/custom"
    assert env["PATH"].startswith("/data/custom/bin:")


def test_version_key_orders_yt_dlp_versions() -> None:
    key = container_entrypoint._version_key
    assert key("2026.8.19") > key("2026.7.4")
    assert key("2026.8.19") > key("2026.8.4")
    assert key("") == ()


def test_a_persisted_copy_older_than_the_image_is_discarded(monkeypatch, tmp_path) -> None:
    """A tree on /data outlives the image around it.

    Left alone it stays first on PATH, so a rebuilt image shipping a newer
    yt-dlp would be shadowed by the old persisted one indefinitely.
    """
    update_dir = tmp_path / "ytdlp"
    (update_dir / "bin").mkdir(parents=True)
    (update_dir / "bin" / "yt-dlp").write_text("#!/bin/sh\n", encoding="utf-8")
    env = {"PATH": f"{update_dir}/bin:/usr/bin", "RELAYTV_YTDLP_UPDATE_DIR": str(update_dir)}

    def _version(_env, *, path=None, user_site=True):
        return "2026.01.01" if path is None else "2026.08.19"  # persisted, image

    monkeypatch.setattr(container_entrypoint, "_yt_dlp_version", _version)
    container_entrypoint._prune_persisted_ytdlp(env)

    assert not (update_dir / "bin" / "yt-dlp").exists()


def test_a_persisted_copy_newer_than_the_image_is_kept(monkeypatch, tmp_path) -> None:
    update_dir = tmp_path / "ytdlp"
    (update_dir / "bin").mkdir(parents=True)
    (update_dir / "bin" / "yt-dlp").write_text("#!/bin/sh\n", encoding="utf-8")
    env = {"PATH": f"{update_dir}/bin:/usr/bin", "RELAYTV_YTDLP_UPDATE_DIR": str(update_dir)}

    def _version(_env, *, path=None, user_site=True):
        return "2026.08.19" if path is None else "2026.01.01"

    monkeypatch.setattr(container_entrypoint, "_yt_dlp_version", _version)
    container_entrypoint._prune_persisted_ytdlp(env)

    assert update_dir.exists(), "the newer persisted copy was thrown away"


def test_a_persisted_copy_that_cannot_run_is_discarded(monkeypatch, tmp_path) -> None:
    """Usually a console-script shebang naming an interpreter the image dropped."""
    update_dir = tmp_path / "ytdlp"
    (update_dir / "bin").mkdir(parents=True)
    (update_dir / "bin" / "yt-dlp").write_text("#!/usr/bin/python3.9\n", encoding="utf-8")
    env = {"PATH": f"{update_dir}/bin:/usr/bin", "RELAYTV_YTDLP_UPDATE_DIR": str(update_dir)}

    monkeypatch.setattr(
        container_entrypoint, "_yt_dlp_version", lambda _env, *, path=None, user_site=True: ""
    )
    container_entrypoint._prune_persisted_ytdlp(env)

    assert not (update_dir / "bin" / "yt-dlp").exists()


def test_a_reverted_install_forces_a_check_despite_a_fresh_timestamp(monkeypatch, tmp_path) -> None:
    """The post-deploy case that kept devices on a stale yt-dlp for hours.

    The state file survives on /data; the install used not to. So after a
    recreate the state said "checked minutes ago" while the binary had gone
    back to the image's copy, and the interval gate suppressed the re-check.
    """
    import time as _time

    env, state_file = _update_env(tmp_path)
    state_file.write_text(
        json.dumps({"last_check_ts": _time.time(), "after_version": "2026.08.19"}), encoding="utf-8"
    )
    pip_calls: list[list[str]] = []
    monkeypatch.setattr(
        container_entrypoint,
        "_yt_dlp_version",
        lambda _env, *, path=None, user_site=True: "2026.07.04",
    )
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "run",
        lambda cmd, **kw: (
            pip_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")
        ),
    )

    container_entrypoint.run_yt_dlp_update(env)

    assert pip_calls, "a reverted install was not re-checked"


def test_a_matching_install_still_honours_the_interval(monkeypatch, tmp_path) -> None:
    import time as _time

    env, state_file = _update_env(tmp_path)
    # Same version and same channel as the state records: nothing has moved, so
    # the interval is the only thing that should decide.
    state_file.write_text(
        json.dumps(
            {"last_check_ts": _time.time(), "after_version": "2026.08.19", "channel": "nightly"}
        ),
        encoding="utf-8",
    )
    pip_calls: list[list[str]] = []
    monkeypatch.setattr(
        container_entrypoint,
        "_yt_dlp_version",
        lambda _env, *, path=None, user_site=True: "2026.08.19",
    )
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "run",
        lambda cmd, **kw: (
            pip_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")
        ),
    )

    assert container_entrypoint.run_yt_dlp_update(env) is False
    assert pip_calls == []


def test_nightly_channel_passes_pre_and_stable_does_not(monkeypatch, tmp_path) -> None:
    """Every release between 2026.7.4 and 2026.8.19 was a .dev0 pre-release.

    `pip install --upgrade` skips those by design, which is how a device sat on
    a six-week-old yt-dlp while every check honestly reported "nothing newer".
    """
    for channel, expect_pre in (("nightly", True), ("stable", False)):
        env, _ = _update_env(tmp_path / channel, RELAYTV_YTDLP_UPDATE_CHANNEL=channel)
        (tmp_path / channel).mkdir(parents=True, exist_ok=True)
        pip_calls: list[list[str]] = []
        monkeypatch.setattr(
            container_entrypoint,
            "_yt_dlp_version",
            lambda _env, *, path=None, user_site=True: "2026.08.19",
        )
        monkeypatch.setattr(
            container_entrypoint.subprocess,
            "run",
            lambda cmd, **kw: (
                pip_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")
            ),
        )
        container_entrypoint.run_yt_dlp_update(env, force=True)
        assert pip_calls, channel
        assert ("--pre" in pip_calls[0]) is expect_pre, channel
        assert pip_calls[0][-1] == "yt-dlp[default,curl-cffi]"


def test_a_failed_nightly_falls_back_to_stable(monkeypatch, tmp_path) -> None:
    """A broken nightly must not leave the device worse off than stable."""
    env, state_file = _update_env(tmp_path)
    (tmp_path / "ytdlp").mkdir(parents=True, exist_ok=True)
    pip_calls: list[list[str]] = []

    def _run(cmd, **kw):
        pip_calls.append(list(cmd))
        rc = 1 if "--pre" in cmd else 0
        return subprocess.CompletedProcess(cmd, rc, "", "boom")

    monkeypatch.setattr(
        container_entrypoint,
        "_yt_dlp_version",
        lambda _env, *, path=None, user_site=True: "2026.08.19",
    )
    monkeypatch.setattr(container_entrypoint.subprocess, "run", _run)

    assert container_entrypoint.run_yt_dlp_update(env, force=True) is True
    assert len(pip_calls) == 2
    assert "--pre" in pip_calls[0] and "--pre" not in pip_calls[1]
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    # The requested channel is what the staleness check compares against, so a
    # fallback must not masquerade as a channel switch.
    assert saved["channel"] == "nightly"
    assert saved["installed_channel"] == "stable"


def test_an_install_that_does_not_run_is_reverted(monkeypatch, tmp_path) -> None:
    env, state_file = _update_env(tmp_path)
    update_dir = tmp_path / "ytdlp"
    (update_dir / "bin").mkdir(parents=True)
    (update_dir / "bin" / "yt-dlp").write_text("#!/bin/sh\n", encoding="utf-8")

    # Prune sees a working copy; the post-install probe finds it unrunnable.
    calls = {"n": 0}

    def _version(_env, *, path=None, user_site=True):
        calls["n"] += 1
        return "2026.07.04" if calls["n"] <= 3 else ""

    monkeypatch.setattr(container_entrypoint, "_yt_dlp_version", _version)
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )

    container_entrypoint.run_yt_dlp_update(env, force=True)

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["ok"] is False
    assert "did not execute" in saved["error"]


def test_the_image_version_probe_ignores_the_persisted_install(monkeypatch) -> None:
    """Stripping PATH alone cannot see the image's yt-dlp.

    PYTHONUSERBASE still steers the import, so /usr/local/bin/yt-dlp would load
    the persisted package and report its version — making the "is the image
    newer?" comparison always compare a version against itself.
    """
    seen: list[dict] = []

    def _run(cmd, **kw):
        seen.append(dict(kw.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, "2026.07.04\n", "")

    monkeypatch.setattr(container_entrypoint.subprocess, "run", _run)
    env = {"PATH": "/data/ytdlp/bin:/usr/local/bin", "PYTHONUSERBASE": "/data/ytdlp"}

    container_entrypoint._yt_dlp_version(env, path="/usr/local/bin", user_site=False)
    assert "PYTHONUSERBASE" not in seen[-1]

    container_entrypoint._yt_dlp_version(env)
    assert seen[-1].get("PYTHONUSERBASE") == "/data/ytdlp"


def test_switching_channel_forces_a_check(monkeypatch, tmp_path) -> None:
    """A recorded stable-only check answered a different question.

    Switching to nightly must not wait out an interval that a stable check
    satisfied, or the switch does nothing for hours — exactly when it is being
    made because playback is broken right now.
    """
    import time as _time

    env, state_file = _update_env(tmp_path, RELAYTV_YTDLP_UPDATE_CHANNEL="nightly")
    (tmp_path / "ytdlp").mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps(
            {"last_check_ts": _time.time(), "after_version": "2026.07.04", "channel": "stable"}
        ),
        encoding="utf-8",
    )
    pip_calls: list[list[str]] = []
    monkeypatch.setattr(
        container_entrypoint,
        "_yt_dlp_version",
        lambda _env, *, path=None, user_site=True: "2026.07.04",
    )
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "run",
        lambda cmd, **kw: (
            pip_calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")
        ),
    )

    container_entrypoint.run_yt_dlp_update(env)

    assert pip_calls, "the channel switch was suppressed by the interval"
    assert "--pre" in pip_calls[0]


def test_pruning_never_touches_anything_but_yt_dlp(tmp_path) -> None:
    """RELAYTV_YTDLP_UPDATE_DIR is operator-supplied and easy to point at /data.

    pip will happily create bin/ and lib/ inside a shared directory, so pruning
    must remove yt-dlp's own files rather than the directory it was told to use
    — otherwise one failed probe deletes settings, history, peers, the device id
    and every upload.
    """
    data = tmp_path / "data"
    (data / "bin").mkdir(parents=True)
    (data / "bin" / "yt-dlp").write_text("#!/bin/sh\n", encoding="utf-8")
    site = data / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    (site / "yt_dlp").mkdir()
    (site / "yt_dlp" / "__init__.py").write_text("", encoding="utf-8")
    (site / "yt_dlp-2026.8.19.dist-info").mkdir()
    (site / "some_other_package").mkdir()

    precious = ["settings.json", "history.json", "peers.json", "device_id"]
    for name in precious:
        (data / name).write_text("precious", encoding="utf-8")
    (data / "uploads").mkdir()
    (data / "uploads" / "movie.mp4").write_text("x", encoding="utf-8")

    container_entrypoint._discard_persisted_ytdlp(data, "test")

    assert data.exists(), "the update directory itself was deleted"
    for name in precious:
        assert (data / name).read_text(encoding="utf-8") == "precious", name
    assert (data / "uploads" / "movie.mp4").exists()
    assert (site / "some_other_package").exists(), "an unrelated package was removed"
    # ...and yt-dlp really is gone.
    assert not (data / "bin" / "yt-dlp").exists()
    assert not (site / "yt_dlp").exists()
    assert not (site / "yt_dlp-2026.8.19.dist-info").exists()


def test_a_stable_fallback_does_not_retrigger_on_every_poll(monkeypatch, tmp_path) -> None:
    """An unavailable nightly must be retried once per interval, not per poll.

    Driven as a full round trip — write the state by really running a fallback,
    then run again — because recording the fallback channel as the *requested*
    one is a write-side bug that reading a hand-built state file cannot catch.
    """
    env, _state_file = _update_env(tmp_path, RELAYTV_YTDLP_UPDATE_CHANNEL="nightly")
    (tmp_path / "ytdlp").mkdir(parents=True, exist_ok=True)
    pip_calls: list[list[str]] = []

    def _run(cmd, **kw):
        pip_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1 if "--pre" in cmd else 0, "", "no nightly")

    monkeypatch.setattr(
        container_entrypoint,
        "_yt_dlp_version",
        lambda _env, *, path=None, user_site=True: "2026.07.04",
    )
    monkeypatch.setattr(container_entrypoint.subprocess, "run", _run)

    # First pass: nightly fails, stable succeeds, and the state is written.
    container_entrypoint.run_yt_dlp_update(env, force=True)
    assert len(pip_calls) == 2

    # Second pass, well inside the interval: nothing has actually changed, so
    # this must skip rather than retry the unavailable nightly.
    pip_calls.clear()
    assert container_entrypoint.run_yt_dlp_update(env) is False
    assert pip_calls == []


def test_a_stale_persisted_copy_is_pruned_even_with_updates_disabled(monkeypatch, tmp_path) -> None:
    """The PATH prefix is unconditional, so pruning must be too.

    Enable auto-update once, turn it off, then deploy an image carrying a newer
    yt-dlp: the old persisted copy would keep winning indefinitely, because
    pruning used to live only inside the update path.
    """
    update_dir = tmp_path / "ytdlp"
    (update_dir / "bin").mkdir(parents=True)
    (update_dir / "bin" / "yt-dlp").write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("RELAYTV_YTDLP_UPDATE_DIR", str(update_dir))
    monkeypatch.setenv("RELAYTV_YTDLP_AUTO_UPDATE", "0")

    def _version(_env, *, path=None, user_site=True):
        return "2026.01.01" if user_site else "2026.08.19"  # persisted vs image

    monkeypatch.setattr(container_entrypoint, "_yt_dlp_version", _version)
    monkeypatch.setattr(container_entrypoint, "_normalize_runtime_defaults", lambda env: None)
    monkeypatch.setattr(container_entrypoint, "_sync_legacy_brand_assets", lambda: None)
    monkeypatch.setattr(container_entrypoint, "refresh_display_credentials", lambda env: dict(env))

    started: list[list[str]] = []

    class _Proc:
        returncode = 0

        def wait(self, *a, **k):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "Popen",
        lambda args, **kw: started.append(list(args)) or _Proc(),
    )

    container_entrypoint.main(["true"])

    assert not (update_dir / "bin" / "yt-dlp").exists(), "the stale copy still shadows the image"


def test_the_installer_interval_default_matches_the_app_default() -> None:
    """The installer omits the variable when it equals its own default.

    If the two defaults drift, regenerating .env silently rewrites an explicit
    schedule — an operator who asked for 24h would quietly get the app default
    instead, with nothing in the file to show it happened.
    """
    installer = (ROOT_DIR / "scripts" / "install.sh").read_text(encoding="utf-8")
    app_default = container_entrypoint._parse_float_env(
        {}, "RELAYTV_YTDLP_AUTO_UPDATE_INTERVAL_HOURS", 6.0
    )

    assert f'YTDLP_AUTO_UPDATE_INTERVAL_HOURS_VAL="{int(app_default)}"' in installer
    assert f'"${{YTDLP_AUTO_UPDATE_INTERVAL_HOURS_VAL}}" != "{int(app_default)}"' in installer


def test_ytdlp_update_start_worker_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    from relaytv_app import ytdlp_update

    monkeypatch.setattr(ytdlp_update, "_WORKER_STARTED", False)

    starts: list[int] = []

    def mock_start(self: object) -> None:
        starts.append(1)

    monkeypatch.setattr(threading.Thread, "start", mock_start)

    ytdlp_update.start_worker()

    ytdlp_update.start_worker()
    ytdlp_update.start_worker()

    assert len(starts) == 1, "worker thread should only be started once"


def test_video_profile_pi_generation_detection() -> None:
    from relaytv_app import video_profile

    assert video_profile._pi_generation("Raspberry Pi 5 Model B Rev 1.0") == 5
    assert video_profile._pi_generation("Raspberry Pi 4 Model B Rev 1.4") == 4
    assert video_profile._pi_generation("Raspberry Pi Compute Module 4 Rev 1.0") == 4
    assert video_profile._pi_generation("Raspberry Pi 400 Rev 1.0") == 4
    assert video_profile._pi_generation("Raspberry Pi 3 Model B Plus Rev 1.3") == 3
    assert video_profile._pi_generation("Raspberry Pi Zero 2 W Rev 1.0") == 3
    assert video_profile._pi_generation("Generic Rockchip RK3588") is None


def test_video_profile_av1_allowed_pi4_vs_pi5() -> None:
    from relaytv_app import video_profile

    # Pi 5 has Cortex-A76 cores capable of software AV1 decode via dav1d
    assert (
        video_profile._av1_allowed("aarch64", ["libdav1d"], model="Raspberry Pi 5 Model B Rev 1.0")
        is True
    )
    # Pi 4 and earlier cannot decode AV1 in software without CPU lockup
    assert (
        video_profile._av1_allowed("aarch64", ["libdav1d"], model="Raspberry Pi 4 Model B Rev 1.4")
        is False
    )
    assert (
        video_profile._av1_allowed(
            "aarch64", ["libdav1d"], model="Raspberry Pi 3 Model B Plus Rev 1.3"
        )
        is False
    )
    # x86_64 allows AV1 if dav1d is available
    assert video_profile._av1_allowed("x86_64", ["libdav1d"]) is True
    assert video_profile._av1_allowed("x86_64", []) is False


def test_installer_pi_video_nodes_include_hevc_and_dma() -> None:
    install_text = (ROOT_DIR / "scripts/install.sh").read_text()
    assert "/dev/video19" in install_text
    assert "/dev/media0" in install_text
    assert "/dev/dma_heap" in install_text
    assert "detect_pi_generation" in install_text


def test_video_profile_pi_generation_env_override(monkeypatch) -> None:
    from relaytv_app import video_profile

    monkeypatch.setenv("RELAYTV_PI_GENERATION", "5")
    assert video_profile._pi_generation("Raspberry Pi 4 Model B Rev 1.4") == 5
    monkeypatch.setenv("RELAYTV_PI_GENERATION", "4")
    assert video_profile._pi_generation("Raspberry Pi 5 Model B Rev 1.0") == 4
    monkeypatch.delenv("RELAYTV_PI_GENERATION", raising=False)
