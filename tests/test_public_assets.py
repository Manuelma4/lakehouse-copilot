import pytest

from arena_copilot.public_assets import write_public_asset


@pytest.mark.parametrize("existing", [True, False])
def test_public_asset_export_refuses_destination_links(tmp_path, existing):
    original = tmp_path / "original.json"
    output = tmp_path / "public.json"
    if existing:
        original.write_text("retained asset", encoding="utf-8")
    output.symlink_to(original)

    with pytest.raises(ValueError, match="destination is a symbolic link"):
        write_public_asset(output, '{"new":true}\n')

    assert output.is_symlink()
    if existing:
        assert original.read_text(encoding="utf-8") == "retained asset"
    else:
        assert not original.exists()
