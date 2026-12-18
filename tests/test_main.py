import pytest

from orderly_gui.main import main


def test_main(capsys: pytest.CaptureFixture[str]) -> None:
    main()
    assert "Hello from orderly-gui!" in capsys.readouterr().out
