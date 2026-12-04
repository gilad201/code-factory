from splitbill.cli import main


def test_prints_each_share(capsys):
    assert main(["90", "3"]) == 0
    assert capsys.readouterr().out.splitlines() == ["person 1: 30.00", "person 2: 30.00", "person 3: 30.00"]
