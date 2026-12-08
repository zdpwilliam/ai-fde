"""架构渲染的三条硬要求：出得对、名固定、能重绘。

不做像素比对（渲染细节会随字体与版本漂移），只钉住「可交付」的几件事：
PNG 魔数、文件名稳定、入口返回 0。图的内容正确性靠人看，代码只保证它不会静默不画。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import render_architecture as ra

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture(scope="module")
def rendered(tmp_path_factory) -> dict:
    out = tmp_path_factory.mktemp("figures")
    return ra.render_all(out)


def test_render_three_pngs(rendered):
    assert len(rendered) == 3
    for name, path in rendered.items():
        assert path.exists(), name
        head = path.read_bytes()[:8]
        assert head == PNG_MAGIC, f"{name} 不是 PNG"
        assert path.stat().st_size > 50_000, f"{name} 太小，可能是空白画布"


def test_filenames_stable(rendered):
    assert set(rendered) == {ra.PNG_OVERVIEW, ra.PNG_LIFECYCLE, ra.PNG_DURABILITY}


def test_main_accepts_out_dir(tmp_path):
    assert ra.main(["--out", str(tmp_path)]) == 0
    assert (tmp_path / ra.PNG_OVERVIEW).exists()


def test_font_setup_returns_a_name():
    name = ra._setup_fonts()
    assert isinstance(name, str) and name


def test_rerender_is_byte_identical(tmp_path):
    # 文档承诺「确定性重绘」（改了代码才该变图）；时间戳/随机数混进去这一条会红
    first = ra.render_all(tmp_path / "a")
    second = ra.render_all(tmp_path / "b")
    for name in first:
        assert first[name].read_bytes() == second[name].read_bytes(), f"{name} 两次渲染不一致"
