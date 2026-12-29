"""Conformance fixture providing SDK login ceremonies at a real command ingress."""

from dataclasses import replace

from sayu_loader.sayu import module as loader
from yomihime_game_link_sdk import (
    CapabilityResult,
    DisplayDocument,
    Privacy,
    ResultStatus,
    TextBlock,
)


class Factory:
    async def create(self, services):
        import sayu_player_fixture_state as state

        class Module(loader.Module):
            def handlers(self):
                handlers = super().handlers()
                capability = getattr(state,"capability","account")
                actual = handlers.capabilities[capability]

                class Account:
                    async def invoke(self, context, parameters):
                        text = parameters["text"]
                        state.identities[context.actor_id] = actual.module.event(
                            context, True
                        )
                        if text == "fixture-begin":
                            state.session = await services.accounts.begin_login(context)
                        elif text.startswith("fixture-begin "):
                            source_id = text.removeprefix("fixture-begin ")
                            state.session = await services.accounts.begin_login(
                                context, source_id=source_id
                            )
                        elif text == "fixture-confirm":
                            await services.accounts.confirm_player_login(
                                context, state.session, state.code
                            )
                        elif text == "fixture-revoke":
                            ref = await services.accounts.status(context)
                            await services.accounts.revoke(context, ref)
                        elif text.startswith("fixture-revoke "):
                            ref = await services.accounts.status(
                                context, source_id=text.removeprefix("fixture-revoke ")
                            )
                            assert ref is not None
                            await services.accounts.revoke(context, ref)
                        else:
                            result = await actual.invoke(context, parameters)
                            if state.observe_result is not None:
                                await state.observe_result(services, context, result)
                            return result
                        return CapabilityResult(
                            "fixture-login",
                            ResultStatus.SUCCESS,
                            DisplayDocument(
                                "fixture",
                                "authorization",
                                (TextBlock("completed"),),
                                privacy=Privacy.PRIVATE,
                            ),
                            privacy=Privacy.PRIVATE,
                        )

                return replace(
                    handlers,
                    capabilities={**handlers.capabilities, capability: Account()},
                )

        return Module(state.key, services)
