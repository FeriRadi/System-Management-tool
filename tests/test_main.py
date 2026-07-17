from unittest.mock import MagicMock, patch

import main


@patch("main.BackgroundService")
def test_main_starts_service_and_runs_forever(mock_service_cls):
    mock_service = MagicMock()
    mock_service.database.list_active_user_ids.return_value = [1]
    mock_service_cls.return_value = mock_service

    result = main.main()

    assert result == 0
    mock_service.start.assert_called_once()
    mock_service.run_forever.assert_called_once()


@patch("main.BackgroundService")
def test_main_warns_when_no_active_users(mock_service_cls, caplog):
    mock_service = MagicMock()
    mock_service.database.list_active_user_ids.return_value = []
    mock_service_cls.return_value = mock_service

    with caplog.at_level("WARNING"):
        main.main()

    assert any("No active users" in message for message in caplog.messages)
