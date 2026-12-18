"""In-person party rules enforced by real clients and checked in the server database."""

import asyncio

import pytest

from wowswarm.client import packets

pytestmark = pytest.mark.server

# Walkable Northshire points: the first is just outside /say range, and the second
# is outside the server's visibility grid. Both paths come from the navigation mesh.
FAR_SAY = (-8985.33, -149.461, 82.0318)
OUT_OF_SIGHT = (-8985.19, -247.84, 73.5383)


async def wait_visible(viewer, other):
    assert await viewer.wait_until(
        lambda: any(
            obj.guid == other.guid and obj.name == other.character.name
            for obj in viewer.objects.objects.values()
        ),
        timeout=20,
    )


def nearby_player(client, name, radius=30):
    return next(
        (
            unit
            for unit in client.nearby(radius)
            if unit.get("type") == "player" and unit.get("name") == name
        ),
        None,
    )


def test_in_range_invitation_and_acceptance_creates_a_server_party(world, eventually, saveall):
    async def scenario(new_client):
        leader = await new_client()
        member = await new_client()
        await wait_visible(leader, member)
        await wait_visible(member, leader)

        target = nearby_player(leader, member.character.name, radius=30)
        assert target is not None, leader.nearby(30)
        result = await leader.invite(int(target["guid"], 16))
        assert result["result"] == "invited", result
        assert await member.wait_until(lambda: member.party["invitation"] is not None)
        invitation = member.party["invitation"]
        assert invitation["name"] == leader.character.name and invitation["distance"] < 5

        assert await member.accept_invite() == {"result": "joined"}
        assert await leader.wait_until(
            lambda: (
                {m["guid"] for m in leader.party["members"]}
                == {f"0x{leader.guid:016X}", f"0x{member.guid:016X}"}
            )
        )
        assert member.party["leader"] == f"0x{leader.guid:016X}"
        assert all(m["visible"] for m in leader.party["members"])

        await asyncio.to_thread(
            eventually,
            "characters",
            "SELECT gm.member_guid AS member, g.leader_guid AS leader "
            "FROM groups g JOIN group_member gm ON gm.group_id=g.group_id "
            "WHERE gm.member_guid IN (%s, %s)",
            leader.guid,
            member.guid,
            check=lambda rows: (
                {row["member"] for row in rows} == {leader.guid, member.guid}
                and all(row["leader"] == leader.guid for row in rows)
            ),
            before=saveall,
        )
        for client in (leader, member):
            assert not client.journal.query(["unparsed", "client_error"])

    world(scenario)


def test_remote_invites_and_hidden_party_state_are_filtered_from_observations(world, query):
    async def scenario(new_client):
        leader = await new_client()
        member = await new_client()
        await wait_visible(leader, member)
        await wait_visible(member, leader)
        start = (leader.position.x, leader.position.y, leader.position.z)

        # Still visible, but outside the 25-yard /say range. The public action
        # surface cannot send this invitation; the trusted test client bypasses it
        # to prove that the receiver also declines it automatically.
        assert (await leader.move_to(*FAR_SAY))["result"] == "arrived"
        assert await member.wait_until(
            lambda: any(
                obj.guid == leader.guid
                and obj.current_position() is not None
                and obj.current_position().distance_to(member.position) > 30
                for obj in member.objects.objects.values()
            )
        )
        far = nearby_player(leader, member.character.name, radius=60)
        assert far is not None and far["distance"] > 25
        before_invites = len(member.journal.query(["party_invite"]))
        assert (await leader.invite(int(far["guid"], 16)))["reason"] == "out_of_say_range"
        await leader._send_group_invite_to_name(member.character.name)
        assert await leader.wait_until(
            lambda: any(
                event["name"] == member.character.name
                for event in leader.journal.query(["party_invite_declined"])
            )
        )
        assert len(member.journal.query(["party_invite"])) == before_invites
        assert not query(
            "characters",
            "SELECT group_id FROM group_member WHERE member_guid = %s",
            member.guid,
        )

        # Return to /say range and form the party through the public client API.
        assert (await leader.move_to(*start))["result"] == "arrived"
        assert await member.wait_until(
            lambda: any(
                obj.guid == leader.guid
                and obj.current_position() is not None
                and obj.current_position().distance_to(member.position) < 5
                for obj in member.objects.objects.values()
            )
        )
        near = nearby_player(leader, member.character.name, radius=30)
        assert near is not None
        assert (await leader.invite(int(near["guid"], 16)))["result"] == "invited"
        assert await member.wait_until(lambda: member.party["invitation"] is not None)
        assert (await member.accept_invite())["result"] == "joined"
        assert await leader.wait_until(lambda: len(leader.party["members"]) == 2)

        # Move outside the server's visibility grid. Party stats still arrive over
        # the group protocol when requested, and raid icons are broadcast to the
        # group, but neither may enter the client journal while the unit is hidden.
        assert (await leader.move_to(*OUT_OF_SIGHT))["result"] == "arrived"
        assert await leader.wait_until(lambda: member.guid not in leader.objects.objects)
        assert await member.wait_until(lambda: leader.guid not in member.objects.objects)
        hidden = next(
            item for item in leader.party["members"] if item["guid"] == f"0x{member.guid:016X}"
        )
        assert hidden["visible"] is False
        assert not {"position", "health", "zone"} & hidden.keys()

        before_stats = leader._discarded_party_member_updates
        before_stat_events = len(leader.journal.query(["party_member_changed"]))
        leader.conn.send(packets.CMSG_REQUEST_PARTY_MEMBER_STATS, packets.guid_body(member.guid))
        await leader.conn.drain()
        await leader.sync()
        assert await leader.wait_until(
            lambda: leader._discarded_party_member_updates > before_stats
        ), leader.journal.query(["unparsed", "client_error"])
        assert len(leader.journal.query(["party_member_changed"])) == before_stat_events

        before_targets = leader._discarded_raid_targets
        before_target_events = len(leader.journal.query(["raid_target", "raid_targets"]))
        leader.conn.send(
            packets.MSG_RAID_TARGET_UPDATE,
            packets.raid_target(1, member.guid),
        )
        await leader.conn.drain()
        assert await leader.wait_until(lambda: leader._discarded_raid_targets > before_targets)
        assert len(leader.journal.query(["raid_target", "raid_targets"])) == before_target_events
        assert leader.raid_targets == []

        for client in (leader, member):
            assert not client.journal.query(["unparsed", "client_error"])

    world(scenario, timeout=180)
