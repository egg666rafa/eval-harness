"""No-model adapter for the synthetic lifecycle smoke (not an ability score)."""
import shutil

from harbor.agents.base import BaseAgent

from .evidence import atomic_json, files, read, require


class FixtureAgent(BaseAgent):
    def __init__(self, *args, readiness_command, **kwargs):
        super().__init__(*args, **kwargs)
        self.command = readiness_command

    @staticmethod
    def name():
        return 'evalharness-scripted'

    def version(self):
        return '1'

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        result = await environment.exec(self.command, timeout_sec=40)
        require(result.return_code == 0, 'Scripted fixture failed')


def freeze(scope, artifacts, execution, contract):
    dest = scope / 'frozen-artifacts'
    expected = files(artifacts)
    shutil.copytree(artifacts, dest)
    require(files(dest) == expected, 'Workspace snapshot drift')
    atomic_json(scope / 'workspace-snapshot.json', {'files': expected, 'execution': execution, 'contract': contract})
    return dest


def open_snapshot(scope, contract):
    manifest = read(scope / 'workspace-snapshot.json')
    dest = scope / 'frozen-artifacts'
    require(manifest['contract'] == contract and files(dest) == manifest['files'], 'Workspace snapshot drift')
    return dest
