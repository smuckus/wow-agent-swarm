"""Trainer offers and transactions observed through the normal player UI."""

from wowswarm.client import packets
from wowswarm.client.gameplay import guid_text, reason_name
from wowswarm.client.objects import UNIT_NPC_FLAG_TRAINER, F
from wowswarm.client.spells import describe_spells

TRAINER_STATES = {"green": "available", "red": "unavailable", "gray": "known"}


class TrainerMixin:
    def _reset_trainer_observations(self) -> None:
        self._trainer_offers: tuple[int, set[int]] | None = None

    def _trainer_error(self, trainer: int) -> str | None:
        creature = self.objects.get(trainer)
        if (
            creature is None
            or creature.kind != "creature"
            or not creature.fields.get(F.UNIT_NPC_FLAGS, 0) & UNIT_NPC_FLAG_TRAINER
            or creature.fields.get(F.UNIT_HEALTH, 1) <= 0
        ):
            return "trainer_not_visible"
        position = creature.current_position()
        if position is None or self.position is None or position.distance_to(self.position) > 5:
            return "trainer_out_of_range"
        if self.conn is None:
            return "not_connected"
        return None

    async def list_trainer(self, trainer: int) -> dict:
        """Open the trainer screen and return the offers sent to this character."""
        async with self._actions:
            action = "list_trainer"
            if error := self._trainer_error(trainer):
                return self._failure(action, error, trainer=guid_text(trainer))
            self._trainer_offers = None
            reply = await self._game_request(
                action,
                packets.CMSG_TRAINER_LIST,
                packets.guid_body(trainer),
                lambda p: p.name == "SMSG_TRAINER_LIST" and p.message.guid == trainer,
                trainer=guid_text(trainer),
            )
            if reply is None:
                return self._failure(action, "timeout", trainer=guid_text(trainer))
            trainer_list = reply.message
            metadata = {
                spell["id"]: spell
                for spell in describe_spells(
                    [row.spell for row in trainer_list.spells], data_dir=self.settings.data_dir
                )
            }
            # The generated protocol reader names the two profession fields
            # ``talent_point_cost`` and ``first_rank``. In 1.12 they report
            # whether a primary profession can be learned and whether this is
            # the first rank of one.
            offers = [
                {
                    "offer": row.spell,
                    "name": metadata[row.spell]["name"],
                    "rank": metadata[row.spell]["rank"],
                    "state": TRAINER_STATES.get(row.state.name.lower(), "unknown"),
                    "price": row.spell_cost,
                    "required_level": row.required_level,
                    "required_skill": row.required_skill.value,
                    "required_skill_value": row.required_skill_value,
                    "required_spells": [spell for spell in row.required_spells if spell],
                    "first_profession_rank": bool(row.first_rank),
                    "can_learn_profession": bool(row.talent_point_cost),
                }
                for row in trainer_list.spells
            ]
            self._trainer_offers = (trainer, {row["offer"] for row in offers})
            screen = {
                "trainer": guid_text(trainer),
                "trainer_type": trainer_list.trainer_type,
                "greeting": trainer_list.greeting,
                "offers": offers,
            }
            self.journal.record("trainer_offers", **screen)
            return {"result": "opened", **screen}

    async def train_spell(self, trainer: int, offer: int) -> dict:
        """Buy an observed trainer offer and wait for the server's response."""
        async with self._actions:
            action = "train_spell"
            if error := self._trainer_error(trainer):
                return self._failure(action, error, trainer=guid_text(trainer))
            if self._trainer_offers is None or self._trainer_offers[0] != trainer:
                return self._failure(action, "trainer_not_open")
            if offer not in self._trainer_offers[1]:
                return self._failure(action, "spell_not_offered", offer=offer)
            result = {"trainer": guid_text(trainer), "offer": offer}
            reply = await self._game_request(
                action,
                packets.CMSG_TRAINER_BUY_SPELL,
                packets.trainer_spell(trainer, offer),
                lambda p: (
                    p.name in ("SMSG_TRAINER_BUY_SUCCEEDED", "SMSG_TRAINER_BUY_FAILED")
                    and p.message.guid == trainer
                    and p.message.id == offer
                ),
                **result,
            )
            if reply is None:
                return self._failure(action, "timeout", **result)
            if reply.name == "SMSG_TRAINER_BUY_FAILED":
                return self._failure(action, reason_name(reply.message.error), **result)
            self.journal.record("spell_trained", **result)
            return {"result": "trained", **result}
