# SPDX-License-Identifier: GPL-3.0-only
"""Exercise the actual GUI setup statements without requiring Qt in CI.

winId() and WA_NativeWindow create native children, rather than merely reading
or labeling a widget. These tests pin those side effects at both call sites;
physical composition and motion are additionally checked on the device.
"""
import ast
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from relaytv_app import qt_shell_app

pytestmark = pytest.mark.native


def _run_setup_statement(kind, namespace):
    tree = ast.parse(inspect.getsource(qt_shell_app.main))
    assert kind == 'video'
    matches = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)
               and any(isinstance(t, ast.Name) and t.id == 'wid' for t in node.targets)
               and 'video_widget.winId()' in ast.unparse(node)]
    assert len(matches) == 1, 'Expected exactly one mpv embed window-ID setup'
    statement = matches[0]
    code = compile(ast.Module(body=[statement], type_ignores=[]), '<Qt window setup>', 'exec')
    exec(code, namespace)


@pytest.mark.parametrize('use_libmpv', [True, False])
def test_overlay_native_child_is_only_created_for_subprocess_mpv(use_libmpv):
    assert '_configure_web_overlay(' in inspect.getsource(qt_shell_app.main)
    overlay = Mock()
    qt_ns = SimpleNamespace(
        WA_AlwaysStackOnTop=object(),
        WA_NativeWindow=object(),
        WA_TranslucentBackground=object(),
        WA_TransparentForMouseEvents=object(),
        transparent=object(),
    )
    qt_shell_app._configure_web_overlay(
        overlay,
        qt_ns=qt_ns,
        child=True,
        use_libmpv=use_libmpv,
        is_wayland=False,
    )
    native_calls = [
        call for call in overlay.setAttribute.call_args_list
        if call.args and call.args[0] is qt_ns.WA_NativeWindow
    ]
    if use_libmpv:
        assert native_calls == []
    else:
        assert len(native_calls) == 1
        assert native_calls[0].args == (qt_ns.WA_NativeWindow, True)


@pytest.mark.parametrize('use_libmpv', [True, False])
def test_video_native_window_id_is_only_created_for_subprocess_mpv(use_libmpv):
    video = Mock()
    video.winId.return_value = 1234
    namespace = {'use_libmpv': use_libmpv, 'video_widget': video}
    _run_setup_statement('video', namespace)
    if use_libmpv:
        video.winId.assert_not_called()
        assert namespace['wid'] == 0
    else:
        video.winId.assert_called_once_with()
        assert namespace['wid'] == 1234
