import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def load_announcer_module():
    fake_wca = types.ModuleType("src.wca_function")
    fake_wca.is_special_fmc_comp = lambda name: name in {
        "FMC World 2027",
        "FMC Europe 2027",
    }
    fake_db = types.ModuleType("src.db")
    fake_hardstorage = types.ModuleType("src.hardstorage")

    module_path = (
        Path(__file__).parents[1]
        / "src"
        / "Cogs"
        / "02_wca"
        / "04_annoucer.py"
    )
    spec = importlib.util.spec_from_file_location("announcer_under_test", module_path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "src.wca_function": fake_wca,
        "src.db": fake_db,
        "src.hardstorage": fake_hardstorage,
    }):
        spec.loader.exec_module(module)
    return module


ANNOUNCER = load_announcer_module()


class AnnouncerSpecialCompetitionTests(unittest.TestCase):
    def test_wc2027_is_included_by_explicit_id(self):
        self.assertTrue(ANNOUNCER._is_special_announcer_comp({
            "id": "WC2027",
            "name": "MoYu WCA World Championship 2027",
        }))

    def test_existing_fmc_special_competitions_remain_included(self):
        self.assertTrue(ANNOUNCER._is_special_announcer_comp({
            "id": "FMCWorld2027",
            "name": "FMC World 2027",
        }))

    def test_unlisted_distant_competition_is_not_special(self):
        self.assertFalse(ANNOUNCER._is_special_announcer_comp({
            "id": "SomeCompetition2027",
            "name": "Some Competition 2027",
        }))


if __name__ == "__main__":
    unittest.main()
