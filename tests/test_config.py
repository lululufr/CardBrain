import pytest

from cardbrain.config import Settings


def test_base_urls_get_https_and_no_trailing_slash(tmp_path):
    s = Settings(data_dir=tmp_path, public_base_url="cardbrain.lululu.fr/", admin_base_url="adm-cardbrain.lululu.fr")
    assert s.public_base_url == "https://cardbrain.lululu.fr"
    assert s.mcp_url == "https://cardbrain.lululu.fr/mcp"
    assert s.admin_base_url == "https://adm-cardbrain.lululu.fr"
    assert s.public_host_header == "cardbrain.lululu.fr"


def test_rejects_non_http_urls(tmp_path):
    with pytest.raises(ValueError):
        Settings(data_dir=tmp_path, public_base_url="ftp://x")
