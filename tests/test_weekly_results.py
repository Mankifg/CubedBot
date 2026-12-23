import sys
import unittest
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


def load_results(db):
    # The cog loads moderator and guild settings at import time.
    module = "src.Cogs.01_normal.01_results"
    with patch.dict(sys.modules, {"src.db": db}):
        for name in ("src", "src.functions", "src.guild_access", module):
            sys.modules.pop(name, None)
        return import_module(module)


def participant(user_id, events):
    attempts = [{"id": event, "data": times} for event, times in events.items()]
    return {
        "user_id": user_id,
        "data": {"adata": {"points": 0}, "solves": [{"week": "test", "data": attempts}]},
    }


class WeeklyResultsTests(unittest.IsolatedAsyncioTestCase):
    async def run_results(self, rows, add_points=True):
        config = {1: {"current": {"name": "test"}}, 2: [42], 8: {"primary_guild_id": 1}}
        self.db = Mock()
        self.db.load_second_table_idd.side_effect = lambda key: {"data": config[key]}
        self.db.get_all_data.return_value = rows
        self.db.get_user_data.side_effect = {row["user_id"]: row for row in rows}.__getitem__
        results = load_results(self.db)
        bot = Mock(fetch_user=AsyncMock(
            side_effect=lambda uid: SimpleNamespace(display_name=f"P{uid}")
        ))
        self.ctx = Mock(
            guild_id=1, author=Mock(roles=[Mock(id=42)]), send=AsyncMock(), respond=AsyncMock()
        )
        cog = results.resultsCog(bot)
        with patch.object(results.asyncio, "sleep", new_callable=AsyncMock):
            await cog.results.callback(cog, self.ctx, add_points)
        return [call.kwargs["embed"] for call in self.ctx.send.await_args_list]

    async def test_two_all_dnf_blind_entries_do_not_block_other_events(self):
        rows = [
            participant(1, {"333": [1000] * 5, "333bf": [-1] * 5}),
            participant(2, {"222": [200] * 5, "333bf": [-1] * 5}),
        ]
        embeds = await self.run_results(rows)
        self.assertEqual([e.title for e in embeds[1:]], [
            "3x3x3", "2x2x2", "Tedenska lestvica", "Skupna lestvica",
        ])
        self.assertEqual([row["data"]["adata"]["points"] for row in rows], [100, 100])
        self.assertEqual(self.db.save_user_data.call_count, 2)

    async def test_valid_tie_uses_best_single_and_preview_awards_nothing(self):
        embeds = await self.run_results([
            participant(1, {"333": [90, 100, 100, 100, -1]}),
            participant(2, {"333": [80, 100, 100, 100, 120]}),
            participant(3, {"333": [-1] * 5}),
            participant(4, {"333": [-1, -1, 100, 100, 100]}),
        ], add_points=False)
        self.assertEqual(embeds[1].fields[0].value.splitlines(), [
            "1. P2 - **1.00** - _100_", "2. P1 - **1.00** - _80_",
        ])
        self.db.save_user_data.assert_not_called()

    async def test_blind_valid_single_still_scores_and_all_dnfs_get_no_points(self):
        rows = [
            participant(1, {"333bf": [-1] * 5}),
            participant(2, {"333bf": [-1, -1, 4567, -1, -1]}),
            participant(3, {"333bf": [-1] * 5}),
        ]
        embeds = await self.run_results(rows)
        self.assertEqual(embeds[1].fields[0].value.strip(), "1. P2 - **45.67** - _100_")
        self.db.save_user_data.assert_called_once_with(rows[1])
        self.assertEqual([row["data"]["adata"]["points"] for row in rows], [0, 100, 0])

    async def test_no_ranked_results_gives_only_private_feedback(self):
        await self.run_results([participant(1, {"333bf": [-1] * 5})])
        self.ctx.send.assert_not_awaited()
        self.assertTrue(self.ctx.respond.await_args.kwargs["ephemeral"])
        self.assertIn("veljavnih", self.ctx.respond.await_args.args[0])
        self.db.save_user_data.assert_not_called()
