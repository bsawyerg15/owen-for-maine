"""Set up the world a sourcing agent eval trial runs in: a workspace that points at a running fixture server.

    with FixtureServer(routes) as server:
        world = build_world("maine_legislature", server, seed_files={...}, last_updated="2026-05-08")
        before = world.workspace.snapshot(world.env.source["data_dir"])
        result, run = await _run(world.env)
"""
import copy
from dataclasses import dataclass
from urllib.parse import urlsplit

from agents.common import get_source
from agents.sourcing_agent import SourcingEnv
from evals.harness.workspace import Workspace


@dataclass
class World:
    workspace: Workspace
    env: SourcingEnv

    @property
    def data_dir(self):
        return self.env.source["data_dir"]

    def snapshot(self):
        return self.workspace.snapshot(self.data_dir)


def _origin(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def build_world(source_key, server, seed_files, last_updated):
    """A workspace with a_Configs copied (live URLs pointed at the fixture server) and the source's data dir seeded.

    seed_files is what we "already have": {file name: bytes}. last_updated is what the source config says."""
    real = get_source(source_key)
    live_origin = _origin(real["url"])  # e.g. https://legislature.maine.gov

    source = copy.deepcopy(real)
    source["url"] = real["url"].replace(live_origin, server.base_url, 1)
    source["last_updated"] = last_updated

    workspace = Workspace()
    try:
        # Rewrite the live origin everywhere in the config copy (runbook, sources_config.py, ...), since the agent can
        # read all of a_Configs; a stray live URL would send it at the real site, where it'd be blocked
        workspace.copy_from_repo("a_Configs", {live_origin: server.base_url})
        workspace.seed(source["data_dir"], seed_files)
        env = SourcingEnv.workspace(workspace.root, source_key, source, ca_cert=server.ca_cert)
    except Exception:
        workspace.cleanup()
        raise
    return World(workspace, env)
