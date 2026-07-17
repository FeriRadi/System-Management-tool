import logging
import threading

from src.utils.user_logging import user_log_context
from src.workspace.user_workspace import UserWorkspace


def test_logs_emitted_inside_context_land_in_the_users_log_file(tmp_path):
    workspace = UserWorkspace(tmp_path, "farzad")
    workspace.ensure_exists()

    logger = logging.getLogger("some.module")
    logger.setLevel(logging.DEBUG)

    with user_log_context(workspace):
        logger.info("Hello from farzad's job")

    log_content = workspace.log_file_path.read_text(encoding="utf-8")
    assert "Hello from farzad's job" in log_content


def test_logs_emitted_outside_context_do_not_land_in_the_users_log_file(tmp_path):
    workspace = UserWorkspace(tmp_path, "farzad")
    workspace.ensure_exists()

    logger = logging.getLogger("some.other.module")
    logger.setLevel(logging.DEBUG)

    with user_log_context(workspace):
        pass  # nothing logged here
    logger.info("This should NOT appear in farzad's log")

    log_content = workspace.log_file_path.read_text(encoding="utf-8")
    assert "This should NOT appear" not in log_content


def test_two_users_logs_are_isolated_from_each_other(tmp_path):
    workspace_a = UserWorkspace(tmp_path, "user_a")
    workspace_b = UserWorkspace(tmp_path, "user_b")
    workspace_a.ensure_exists()
    workspace_b.ensure_exists()

    logger = logging.getLogger("shared.module")
    logger.setLevel(logging.DEBUG)

    results = {}

    def _run_for_user(workspace, message):
        with user_log_context(workspace):
            logger.info(message)

    t_a = threading.Thread(target=_run_for_user, args=(workspace_a, "Message for A"))
    t_a.start()
    t_a.join()

    t_b = threading.Thread(target=_run_for_user, args=(workspace_b, "Message for B"))
    t_b.start()
    t_b.join()

    content_a = workspace_a.log_file_path.read_text(encoding="utf-8")
    content_b = workspace_b.log_file_path.read_text(encoding="utf-8")

    assert "Message for A" in content_a
    assert "Message for B" not in content_a
    assert "Message for B" in content_b
    assert "Message for A" not in content_b


def test_context_restores_previous_username_on_exit(tmp_path):
    from src.utils import user_logging as ul

    workspace_outer = UserWorkspace(tmp_path, "outer_user")
    workspace_inner = UserWorkspace(tmp_path, "inner_user")
    workspace_outer.ensure_exists()
    workspace_inner.ensure_exists()

    with user_log_context(workspace_outer):
        assert ul._thread_local.username == "outer_user"
        with user_log_context(workspace_inner):
            assert ul._thread_local.username == "inner_user"
        assert ul._thread_local.username == "outer_user"
