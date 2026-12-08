"""T6: 网格配置加载（决策 C4 的标准档 12 格）。

为什么把配置本身测起来：
    grid.yaml 是「机时预算」的唯一载体 —— 4 档 seqs × 3 档 batched = 12 格，
    每格「重启容器 + 阶梯加压」约 25 分钟。少写一档不会报错，只会安静地少跑一组，
    等报告出来才发现「有数字但不成矩阵」；profile / SLA 名字打错则更惨：
    真跑起来才发现每一格都在压错负载。所以加载时就校验，不等到第 9 格。
"""
from pathlib import Path

import pytest

from bench.grid_config import DEFAULT_GRID, compose_env, load_grid
from bench.matrix import Cell

GRID_YAML = Path("bench/matrix/grid.yaml")


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "grid.yaml"
    p.write_text(text, encoding="utf-8")
    return p


MINIMAL = """
exp: E1-9
profile: fixed
sla: batch
max_num_seqs: [8, 16]
max_num_batched_tokens: [1024]
qps: [1, 2]
duration_s: 10
concurrency: 4
n: 100
seed: 7
"""


class TestShippedGrid:
    """仓库里那份 grid.yaml 必须就是 C4 的 12 格，不能只是「能解析」。"""

    def test_file_exists_at_planned_path(self):
        assert GRID_YAML.exists(), f"计划点名的路径不存在: {GRID_YAML}"
        assert DEFAULT_GRID == GRID_YAML

    def test_expands_to_twelve_combinations(self):
        g = load_grid(GRID_YAML)
        assert len(g.cells) == 12
        assert {c.seqs for c in g.cells} == {32, 64, 128, 256}

    def test_carries_batched_tiers(self):
        g = load_grid(GRID_YAML)
        assert {c.btok for c in g.cells} == {2048, 4096, 8192}

    def test_declares_exp_profile_and_sla(self):
        g = load_grid(GRID_YAML)
        assert g.exp == "E1-1"
        assert g.profile == "fixed"
        assert g.sla == "standard"

    def test_tiers_are_positive_and_ascending(self):
        g = load_grid(GRID_YAML)
        assert g.tiers, "网格没有阶梯就找不到拐点"
        assert list(g.tiers) == sorted(g.tiers)
        assert all(t > 0 for t in g.tiers)

    def test_cell_path_names_the_coordinates(self, tmp_path):
        """文件名就是坐标：报告里贴一张图，要能反查回是哪一格的文件。"""
        g = load_grid(GRID_YAML)
        c = g.cells[0]
        p = g.cell_path(tmp_path, c)
        assert p.name == (
            f"E1-1__seqs{c.max_num_seqs}__btok{c.max_num_batched_tokens}.jsonl"
        )


class TestLoadGridValidation:
    def test_missing_file_names_the_path(self, tmp_path):
        missing = tmp_path / "nope.yaml"
        with pytest.raises(FileNotFoundError, match="nope.yaml"):
            load_grid(missing)

    def test_unknown_profile_fails_loudly(self, tmp_path):
        p = _write(tmp_path, MINIMAL.replace("profile: fixed", "profile: fixd"))
        with pytest.raises(ValueError, match="profile"):
            load_grid(p)

    def test_unknown_sla_fails_loudly(self, tmp_path):
        p = _write(tmp_path, MINIMAL.replace("sla: batch", "sla: fast"))
        with pytest.raises(ValueError, match="sla"):
            load_grid(p)

    def test_empty_seqs_rejected(self, tmp_path):
        p = _write(tmp_path, MINIMAL.replace("max_num_seqs: [8, 16]", "max_num_seqs: []"))
        with pytest.raises(ValueError, match="max_num_seqs"):
            load_grid(p)

    def test_empty_tiers_rejected(self, tmp_path):
        p = _write(tmp_path, MINIMAL.replace("qps: [1, 2]", "qps: []"))
        with pytest.raises(ValueError, match="qps"):
            load_grid(p)

    def test_nonpositive_duration_rejected(self, tmp_path):
        p = _write(tmp_path, MINIMAL.replace("duration_s: 10", "duration_s: 0"))
        with pytest.raises(ValueError, match="duration_s"):
            load_grid(p)

    def test_non_mapping_document_rejected(self, tmp_path):
        p = _write(tmp_path, "- just\n- a\n- list\n")
        with pytest.raises(ValueError, match="映射"):
            load_grid(p)

    def test_garbage_yaml_rejected_with_path(self, tmp_path):
        p = _write(tmp_path, "exp: [unclosed\n")
        with pytest.raises(ValueError, match="grid.yaml"):
            load_grid(p)


class TestComposeEnv:
    """每格的参数靠环境变量传给 compose —— 键名写错，12 格会静默跑成同一格。"""

    def test_maps_cell_onto_compose_env_names(self):
        env = compose_env(Cell(128, 4096))
        assert env == {
            "MAX_NUM_SEQS": "128",
            "MAX_NUM_BATCHED_TOKENS": "4096",
        }

    def test_values_are_strings_so_subprocess_can_use_them(self):
        env = compose_env(Cell(32, 8192))
        assert all(isinstance(v, str) for v in env.values())
        assert set(env) == {"MAX_NUM_SEQS", "MAX_NUM_BATCHED_TOKENS"}
