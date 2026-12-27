"""Build the plugin-facing AI registry and the native AI-off behavior."""

import ast

from sayu_build.ai import agent
from sayu_build.ai import conversation
from sayu_build.ai import extension
from sayu_build.ai import memory
from sayu_build.ai import message
from sayu_build.ai import persona
from sayu_build.ai import self as self_api
from sayu_build.ai.approval import add_approval_api
from sayu_build.ai.autonomy import autonomy, observer
from sayu_build.ai.bridge import add_bridge_api
from sayu_build.ai.catalog import add_service_api, catalog_layer, finalize_tools
from sayu_build.ai.cognition import add_cognition_api
from sayu_build.ai.command import add_command_api
from sayu_build.ai.content import add_content_api
from sayu_build.ai.fts import add_fts_api
from sayu_build.ai.delivery import add_delivery_api, delivery
from sayu_build.ai.discovery import add_discovery_api
from sayu_build.ai.host_tools import add_host_tools
from sayu_build.ai.http import add_http_api
from sayu_build.ai.identity import add_identity_api
from sayu_build.ai.ingestion import add_ingestion_api
from sayu_build.ai.journal import add_journal_api
from sayu_build.ai.kit import add_kit_api
from sayu_build.ai.lexical import add_lexical_api
from sayu_build.ai.media import add_media_api
from sayu_build.ai.meme import add_meme_api
from sayu_build.ai.multimodal import add_multimodal_api, provider_files
from sayu_build.ai.outbound import outbound
from sayu_build.ai.planning import add_planning_api
from sayu_build.ai.proactive import add_proactive_api
from sayu_build.ai.providers import model_settings
from sayu_build.ai.retrieval import add_retrieval_api
from sayu_build.ai.skill import add_skill_api
from sayu_build.ai.store import add_store_api
from sayu_build.ai.timeline import add_timeline_api
from sayu_build.ai.trigger import trigger_bridge
from sayu_build.ai.web import add_web_api
from sayu_build.ai.wire import add_wire_api
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

DIGESTS = {
    **agent.DIGESTS,
    **memory.DIGESTS,
    **persona.DIGESTS,
    "rag/chunking.py": "7968c11290079960b962cd1535d32d0339cd0e9762465ca99c0e4f9f1feccb25",
    "rag/tool_lexical.py": "c7d1c531333051d998c5dd6063ffb110b9bd896085cf1b1433a526fccc80b050",
    "rag/sparse.py": "7aecc3be46e58981a13c2979ae05c538918da8b765eb84be10a66a4b6606ad64",
    "agent_node/semantic_routing.py": "3fb87baa726de54ec84d2bc314394b2a82683785ff89e22b7e83731947d0ef3f",
    "configs/attribution.py": "79ce6e51cb1ef5efdb5b80bb4fc649920108d6bfe39a65a975bf1dd415c214b7",
    "configs/provider_presets.py": "4d42d38c8d4adfda203f4f39b1571d3e5feaa7fc7eb227b6cb96f4d0f7feadaa",
    "mcp/mcp_presets.py": "892d35ce5d1a0f9f5a4a0d5110b2bcfd6f1ced48fc8e7286de30ce16b037f64d",
    "mcp/credential_store.py": "d004a47b67393e88ee9d18cf7aa9de2d077822b5c96567fecd1334d34446da78",
    "gate.py": "52cfc3b736330cea7799fb2dceb7c5e7d57875a6458fbe039c3efb5a767f69c9",
    "configs/request_headers.py": "279e4bafad4cb3ee76ac1397f617b1caae5eb659fd67847a92604ad4f66e089a",
    "const.py": "98af5c219dce9e78bdf0b6a91c1e0faebececde160d855e6009fcde6bf34247d",
    "agent_errors.py": "b7632d8b7f3316dc1e6b15abc06ab85b9a706ba46fe8ae1195655dcecf5874f9",
    "tool_safety.py": "f59f2a1e3dfa87fb09d9dd8d0924ae26ca8d3a1e11507fc7a169b9c7da246afc",
    "persona/settings.py": "6e88800dbedf9c3e0dd6da9796d576e81adddb183bd5db4c99e889d1fa7e6c6a",
    "prompt_group/render.py": "695dde78d6dff2526d1c0dbdde9af3d97a15267eaf7cc4ea57a1cf882c73ecb0",
    "delivery.py": "63168a848d2ce8b58c448d03b17ddc07854a4bd83034f02f89adb69a3a31c192",
    "utils.py": "34f255a3561e97c570b34a5f18086c775b07fb982fe4ed77067ec4bb5ba7c28e",
    "planning/runtime.py": "82680d5e03a7ff4906fe9951ea938cffae55807bd46aeee6df20f5691f4e0baf",
    "buildin_tools/call_tool.py": "34964008b4e0d907217eb9c260f1039120d4461af2b9b273e89c1df8e42cb2c5",
    "buildin_tools/visibility.py": "e994c2789ceb79c60d62f6d379347d208fceb4789034ab342049c81456381212",
    "buildin_tools/get_time.py": "f6bdcc99661f9bfba60bc296817c85e8680cc6b0e878cbccfcda06c18ec0f17e",
    "buildin_tools/chart_svg.py": "91a31e2efef5fc4780c82077e3953a8c55949fc1377a95c0d7ff8661321e2289",
    "tool_risk.py": "300391ca59f1d4ec91cc38cd7a3c2bcaac2c5c0b84444c8c0de93101f08eccb2",
    "evidence/capture.py": "56c90e8f9e6e437940b63d0ee2b7991261514d152fc098da1735d9b41e28fd23",
    "control/outbound_detectors.py": "0794b665ccf05b22f4b71ec58fdbdb626032e24d2ba898dd3e05de212c6e528a",
    "control/policy_ring.py": "e0e4bc354c234fca91fd846dc7a513a64948923b00da5e9d8e1215c14f9399cf",
    "output_gate.py": "eb67d3018d0566bc25dd11fdd8bb2a31a85c55e40f4d2b526ed5e8dac857f5f6",
    "mcp/pii.py": "f303115fc009b7039a4cc8e8a286e98e40ea1084bff08625439ef18adcf8f40a",
    "autonomy/__init__.py": "3299e7bc5f312560869f37fd9f69b390e6ca91430f7121657704115b9844d382",
    "autonomy/observer.py": "23c4a1886494200736af00064c8a2635c05bf893ad3f5c6cf28907d943693f6a",
    "autonomy/tools.py": "a9b7ad8d47f46256eda44c95e612b923fdd8117301773b54a73e172e6e26bcc8",
    "mcp/server.py": "2ed134b11d9cfa1a2407c6e672caa617a3aa40c6d99088066e7048f884f3fa60",
    "control/__init__.py": "3a87cd232f2625dbc338afa73abac2db085e96c4257b3ebf0ca6cd84bfc2ae6d",
    "control/directive.py": "7832d558e1982115d3c89df356810d38acab75ed8ce64cb538e9da52d0dc1812",
    "multimodal/__init__.py": "34a64429c19febea1027064d52105027f9660e3e9820e17c494e1c4a4efcdfe7",
    "multimodal/gemini_files.py": "618ba08cec20db4ee451748aeec279192f8c7fc81061954499a900ec4300ee52",
    "multimodal/openai_files.py": "d42c8e9dd39afabe798af29c94effbbebb5884520c7fdb987551af60a924f14a",
    "time_display.py": "baa22e625d105bb7a130a932b5d95f95b7c81ef57143b70e8f3532adec443525",
    "rag/embedding/static_mmap.py": "f3573b52ae2d67170362fde3e130509ebb43707e993a7b985c003d23628a425d",
    "persona/resource.py": "ccf747cedb0ece235f01c9c872f7a1d14667fa53bf9ef3d0f26cd5e8ae0616fe",
    "control/angle_guard.py": "6fcffb48149f453099d0eb0aebde912ad6715016695fd532d4f1733c4805b93b",
    "reply_plan.py": "24f9ce1e73c0cc1971e208db3ee95e2c875dde67d039cebf6ae7469c46e46b91",
    "thinking.py": "66e6e30671bcbe9853c9414d6ba853bca79fa8a53fc1e424b078b67c4c9436dd",
    "memory/privacy.py": "576b409b791b3c9f053ee10a5c5adf099f9ae962e2cdd1188895aebccb12b0c1",
    "memory/retrieval/types.py": "5ce0c94283c0eccde58fcb352a4b1f40ff774146415e17fc16ba7694775a270c",
    "capability_agents/registry.py": "96c86e2037bbbadc10f8bf3c12c240aa14df1bb2befdfb0bfdbcdbaa04974e12",
    "mcp/__init__.py": "7f525ecd6414eac2d2854a3b7d4a31a97b04615e20dde26a522f8bdb7364d176",
    "mcp/bind_command.py": "4be727be89c93a2aaf6072a3faac32f6bab4c97403aab774eb460808ccfa47bb",
    "mcp/transport.py": "627776e7d5c005eb094878baaa4097189900622d3df36172a14b77b81c790c6d",
    "mcp/client.py": "15362494e0b0c1725dbeb05c93f164af0490a987fe93f7dad3a9085472194cfe",
    "mcp/mcp_tools_config.py": "cf93d039aa41fca1d20c9bdd8b771fe7cb920d7759bb9149691433004b53bb83",
    "mcp/utils.py": "45262af1bb8dd901d2b41725f7a5f6e2ee47f0c48128f6f4aae6c43a51dbe3bc",
    "mcp/node_profile.py": "6d16b25de9a46043c391aaf28962a5f4b8f25a179552011c72e234ae0a2d2799",
    "mcp/profile_generator.py": "20f849f847206ef5adcafbf56b144b549ca3706f1fcaf8c606e5931e34e09ea6",
    "memory/observer.py": "e4b5608a3f84147938c8286d5ef3b0cea994cb543062cb6a8eb1960d785835ec",
    "persona/models.py": "3afe9d61425f1ec36646fc6c08ccafb07d9a617c45a2172e3b6bf72b8d9b9b72",
    "text_chunk.py": "5fc63bea815cc6ea2c68747ea499789f2ed5f6291b65b7fad7645451cf72efac",
    "memory/scope.py": "98e940aaf7622c02865dc91030636d2d5cedf6f6f08c52babfd48c44834205c5",
    "mcp/config_manager.py": "5f43fc288c196f3683e1f027c154733a3d0acb3a643d088e61657974587525dd",
    "trigger_bridge.py": "c1cef8891d3aebe9ae370cc0509afa241cc2f3bae71998e0bf1011f24d74b134",
    "agent_node/__init__.py": "446b595024d88e0d7ea543fe6dcf98d6348b62c18f07a3f37f11ac2c64d05538",
    "agent_node/models.py": "affbe34c4d100f068eeb5708465e309ed333f4d75ff5113ea0f10b01e13c0f9d",
    "agent_node/registry.py": "41d6ba047e63fbdd1d22962f40867a707a0e69534e12d17a421f2a9650d25584",
    "agent_node/tool_packs.py": "e0c1fd9e93e935f8a272f5014ba4d0d399f24bbf56a05574292141b6084954d5",
    "agent_node/tool_scope.py": "301c322a30e3c04889c3d3bfa8ab5d883a10068b56901b6ec3674384f3f99a58",
    "agent_node/persona_proj.py": "f25a5b7f0d3ae5197d651613fa6326d5a30293afe5f7455fcb67ff6373d0fd4a",
    "base_prompts.py": "ff624118cf8692392b98cc7ea8c24223e37a50e1d7198a7f074d7d47267d1fc7",
    "content_guard.py": "4af6f6df1a07935f956c9dc3191fd653158f7efeeab4695f25c0d037f676c813",
    "prompt_group/catalog.py": "021e3639ce3bc7d310539b4eed60621ee3179a64189c49ec1fe755adfa1e1119",
    "interaction_scaffold.py": "ce3a2fa2cb91f1bab95fadbad00dc164ce0387226d737d8b7f195619650d1742",
    "protocol_text.py": "bbfc987d39102035367834ab276ae2ecb0fd1ab8964ea8bba5b39b59e682433f",
    "persona/speaking_ctx.py": "2f8b1c6504b47532a1c2c1dcc73fcbd686a14e1068ca9690880319c8f3569a80",
    "command_aside/capture.py": "a97ce543c4f6ea20e9a7afdc3941d82f03b55c304203efdb0877ed918e492473",
    "outbound.py": "b2e491915c5dba08a42b97787640cdbada84b61dc151aeb4370029b0fec7a317",
    "configs/models.py": "42c9693a8576034954a0ebeb97938cc1bd7528f3e9d0111cfa0f5cbba10a59fd",
    "configs/provider_router.py": "842a5232c66e2729261a73c49b3d1bf926614199e84c90806d1e19341f2c80d7",
    "quota_guard.py": "1eceace1a2be58b2a70a4eb4d53db8c5b06044c0c495f5c7bfd020e59e02bda8",
    "configs/provider_config_manager.py": "7e7347747bb014a807b5033271ab9110e961146cdb2f3a8718c345e142eeb726",
    "configs/task_kinds.py": "9b5981d643588b83e2ab6af46473047e15ec2756fad527cb5cbc424e7084e0d3",
    "history_format.py": "573d2e0203bdb31fafc21c518c27e5b63eef628c31cf4bfdfae12daac94e28b3",
    "agent_run/support.py": "27bffe940ca28882cd883000f65ee5b2608452a9ace92aada04a74760586ce25",
    "resource.py": "65f1544efb09b2c1cf6eb16b665a0cd563d966947c29654164cf6aba407bdee4",
    "models.py": "732b69feacd049367ddd8a0e11c728f3694429b39e5f084eeb120dafee024306",
    "register.py": "fed4640acf4401ec4bfc10b434c19317e0210f72aba444c187b5433ed46a3559",
    "startup.py": "73fd7b77fd1f6d0d269d4760a27aaab5ec8d4f4c8bd0a9f134dc0bca1d4bc583",
    "tool_health.py": "8dc6201f4313b751c34e1e7066267b19da28ea933aa1c61a799f0da3a174c2ac",
    "entity_index.py": "7bfc77deba27bbd8e81322b2e752d4d931b2fc756c1d48b89fbcff2233fa851b",
    "control/lines.py": "133d453d5adc5e6ec69975b171f132aa86ea7471589c250ac6dc16c2b0f87d7b",
    "schema_brief.py": "dcf9d0473b0b4cff0379c29aa4f60ef07ffe6bb05b02b419895163865c6d30a3",
    "hooks/__init__.py": "650dbb1f812b064d65006a24e74d41b7eed9356f0ed289372e5a3fe58db64a75",
    "hooks/dispatch.py": "e5ece0be2ec5c4225c9ef81887479ef4222ae99dc9485d401af0934764c1db5b",
    "hooks/markers.py": "6c972b56e4a55194a0a19e29ca5f5eb898acee0aa162d38a55d85011ff197bf6",
    "hooks/models.py": "673349b2aed1d76e043720dbf300a8844458f5243b45590371c6425c46b13229",
    "hooks/points.py": "769b9c8ab47f12437fd2d878261dc8f5f43b5a70b3323d187bab875513a389fc",
    "hooks/registry.py": "ed7920b0639649f4525d94c626f5264b3abdd5c09655363c548a7749d736914c",
    "kits/__init__.py": "1ec81c162e00e0a768cb76ef9bacbcb1bf7d3e0901f07a4992f31f416c53dcaf",
    "kits/base.py": "b856aa82b3147b61bb80ebe0461b8208d8b2cc54d5722c4c1161dadd567ed58a",
    "kits/compose.py": "0cad6f704a56935eee9e0b0e28508f097d8367197831dab4c4af3a1457fa9e47",
    "kits/registry.py": "3435bf030b9bf834e4caf9f5c024f41dbc7a3ac4b2bdb664c036a8d0940ba814",
    "configs/ai_config.py": "349a25c0f9dd919f43c8073986cb22a88c63b93f69dbda82355e56ba50aaa603",
    "memory/config.py": "0a35572bfba7615d0ffb11e7ca227872b9aebdb416a66dba0957546d6b216641",
    "rag/__init__.py": "62f04fef77da52ff6dcbbc06db0443ac1a6851540c9c0cf8da3e607ce05de1ca",
    "rag/shell.py": "f6ce35e82bdf7dcee7a847e2b8d47ced38cf56337c021cc9b5ab19c93262bdf6",
    "rag/base.py": "0480de198ff300ea29004d7234ecfb28be97a2b5ca341c3dc1773471ae2016ce",
    "rag/embedding_registry.py": "df8c86c2be109f28685bf76d67e7b9a2f20d06f86a5405184f9223be27d27fe8",
    "rag/embedding/__init__.py": "5707f3cd0aace3af005d6e3a389b3a96aa788dc68fdd530e646891a922834bb9",
    "rag/embedding/factory.py": "058e6183409be664fa7a7c0fa4192e96914b549f3dc576b072a1d6ca6efa9891",
    "rag/embedding/local.py": "5f5219a4fa7eafaf692bb2c28398d7608f94de334b96522f7777a27cb5d94fd1",
    "rag/embedding/openai.py": "ccfa202361e32b05bb3a2771d1c961b490643c73a43b8df0f683c1bb652b9179",
    "rag/embedding/base.py": "1a0e3a818a881012ab22a797804436d01273b03463985bfb199af6f3f7609946",
    "rag/embedding/modality.py": "61ca39cbf78374025b1e0b0f84db7845af5bdf3d3c2b63357f9502669ae44311",
}


def _rag_base(data):
    # Only keep local metadata, hashing, and pre-initialization dimension checks.
    # Never start an embedding client or initiate a model download.
    prelude = """from __future__ import annotations
import hashlib, json, time, uuid
from typing import Awaitable, Callable, Final, Sequence
from gsuid_core.data_store import AI_CORE_PATH
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import ai_config, local_embedding_config, rerank_model_config
from port_errors import Unsupported
LOCAL_QDRANT_DB_PATH = AI_CORE_PATH / "local_qdrant_db"
"""
    names = set("""DEFAULT_DIMENSION EMBEDDING_MODEL_NAME MODELS_CACHE DB_PATH RERANK_MODELS_CACHE
RERANKER_MODEL_NAME TOOLS_COLLECTION_NAME KNOWLEDGE_COLLECTION_NAME IMAGE_COLLECTION_NAME
RAG_BATCH_SIZE RAG_LOCAL_EMBED_BATCH_SIZE RAG_REMOTE_EMBED_BATCH_SIZE RAG_UPSERT_BATCH_SIZE
is_enable_ai is_enable_rerank get_dimension get_strict_dimension ensure_embedding_dimension
get_rag_embed_batch_size get_rag_upsert_batch_size
_cached_embed_bs _cached_upsert_bs _413_TEXT_MARKERS _is_413_error _EmbeddingModelWrapper
embed_texts_with_backoff upsert_points_with_backoff
_DENSE_CALIBRATION_PIVOT get_dense_score_scale scale_dense_threshold calibrate_dense_score
get_point_id calculate_hash embedding_model embedding_provider client init_embedding_model""".split())
    parts = [prelude]
    for node in ast.parse(data).body:
        if isinstance(node, ast.AnnAssign):
            key = node.target.id
        elif isinstance(node, ast.Assign):
            key = getattr(node.targets[0], "id", None)
        else:
            key = getattr(node, "name", None)
        if key not in names:
            continue
        if key == "init_embedding_model":
            node.body = node.body[:3] + ast.parse(
                "raise Unsupported('embedding initialization requires a host backend')"
            ).body
        if key == "ensure_embedding_dimension":
            # Preserve the no-provider error and the known dimension path.
            # Never warm up a replacement provider through the module global.
            node.body[3:] = ast.parse(
                "raise Unsupported('embedding warmup requires a host backend')"
            ).body
        names.remove(key)
        parts.append(ast.unparse(node))
    if names:
        raise ValueError(f"missing RAG declarations: {sorted(names)}")
    return extension.guard_callbacks("\n\n".join(parts))


def _provider(data, local):
    tree = ast.parse(data)
    if local:
        # The built-in model catalogue is pure metadata. Stop before the
        # optional SDK lookup and never import the filesystem-backed loader.
        tree = ast.parse(_declarations(data, """from dataclasses import dataclass
from gsuid_core.ai_core.gate import require_ai_enabled
from .base import EmbeddingProvider
from .static_mmap import find_known_static_model
from port_errors import Unsupported
""", "FastEmbedModelSpec resolve_fastembed_model_spec LocalEmbeddingProvider"))
        resolver = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
        cutoff = next(i for i, n in enumerate(resolver.body) if isinstance(n, ast.ImportFrom)
                      and n.module == "gsuid_core.ai_core.rag.base")
        resolver.body[cutoff:] = ast.parse(
            "raise Unsupported('external embedding catalogues require a host backend')"
        ).body
        blocked = {"__init__"}
        reason = "local embeddings require a host model directory"
    else:
        blocked = {"_call_api", "_call_image_api", "embed", "embed_image"}
        reason = "remote embedding requests require an authorized host transport"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in blocked:
            preflight = "" if local else "require_ai_enabled('embedding')\n"
            node.body = ast.parse(preflight + f"from port_errors import Unsupported\nraise Unsupported({reason!r})").body
            blocked.remove(node.name)
    if blocked:
        raise ValueError(f"missing embedding methods: {sorted(blocked)}")
    return ast.unparse(tree).encode()


def _declarations(data, prelude, names):
    missing = set(names.split())
    parts = [prelude]
    for node in ast.parse(data).body:
        if isinstance(node, ast.Assign):
            key = getattr(node.targets[0], "id", None)
        elif isinstance(node, ast.AnnAssign):
            key = getattr(node.target, "id", None)
        else:
            key = getattr(node, "name", None)
        if key in missing:
            missing.remove(key)
            if key == "__all__":
                public = [item for item in ast.literal_eval(node.value) if item in names.split()]
                parts.append(f"__all__ = {public!r}")
            else:
                parts.append(ast.unparse(node))
    if missing:
        raise ValueError(f"missing AI declarations: {sorted(missing)}")
    return "\n\n".join(parts).encode()


def _node_layer(data, name):
    """Only the current plugin's in-memory nodes and default prompt templates."""
    tree = ast.parse(data)
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name in ("_embed_texts", "_embed_query"):
            # A disabled worker may build local retrieval text, but never
            # dispatch an embedding request through a plugin-replaced model.
            node.body[-1:] = ast.parse("raise _Unsupported('semantic embeddings require a host backend')").body
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name == "_fill_plugin_if_empty":
            node.body = ast.parse("from gsuid_core.ai_core import claim_node\nclaim_node(node)").body
        elif node.name == "_project":
            node.body[:0] = ast.parse("""
from plugin_ai.persona import checked, directory
checked(directory(persona_name) / "persona.md")
""").body
        elif node.name in ("persona_capability_spec", "get_tool_scope"):
            # Only a private role can change a scope. Do not apply the
            # optional-import fallback to configuration or permission failures.
            first = int(ast.get_docstring(node) is not None)
            if isinstance(node.body[-1], ast.Try):
                node.body[-1:] = node.body[-1].body
            node.body[first + 1:first + 1] = ast.parse(
                "from plugin_ai.persona import existing\nexisting(persona_name)"
            ).body
        elif node.name == "format_capability_roster":
            node.body[-2:] = ast.parse("""
from gsuid_core.ai_core.prompt_group.catalog import _ROSTER_WRAP
return _ROSTER_WRAP.replace('{{lines}}', '\\n'.join(lines))
""").body
    return _guarded(ast.unparse(tree).encode(), name)


def _local_execution(fn):
    """Keep native checks, timeouts, health and result handling for a direct call."""
    # ToolReturn is optional for the basic worker. Compare against the actual
    # SDK class when supplied, without loading an SDK merely to handle text.
    sdk = next(n for n in fn.body if isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai")
    fn.body.remove(sdk)
    # Let GsCore decide when to run inline. A command-only transport is
    # never an independent delivery channel, even while it is connected.
    inner = next(n for n in fn.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_execute_post_approval")
    inline = next(n for n in inner.body if isinstance(n, ast.If) and ast.unparse(n.test) == "not ran_in_bg_grace")
    result = next(n for n in inner.body if isinstance(n, ast.If) and ast.unparse(n.test) == "isinstance(raw_result, ToolReturn)")
    # The callback itself may have performed the first lazy SDK import.
    inner.body.insert(inner.body.index(result), ast.parse(
        'ToolReturn = getattr(sys.modules.get("pydantic_ai.messages"), "ToolReturn", ())'
    ).body[0])
    # Both reply routes and private state grants belong to the calling task.
    # Apply the deadline there. Never hand either grant to a child task.
    timed = next(n for n in inline.body if isinstance(n, ast.If) and ast.unparse(n.test) == "timeout is None")
    original = timed.orelse
    timeout_handler = next(n for n in original if isinstance(n, ast.Try)).handlers[0]
    expired = next(n for n in timeout_handler.body if isinstance(n, ast.If) and "_task.done" in ast.unparse(n.test))
    local = ast.parse("""
if current_reply() is not None or has_task_owner():
    limit = asyncio.timeout(timeout)
    try:
        async with limit:
            if timeout <= 0:
                await asyncio.sleep(0)
            raw_result = await _invoke()
    except asyncio.TimeoutError as inner_exc:
        pass
""").body[0]
    # Retain the two distinct native messages for inner and wrapper timeouts.
    local.body[-1].handlers[0].body = [
        n for n in timeout_handler.body
        if not (isinstance(n, ast.Expr) and "_drop_running_task" in ast.unparse(n))
    ]
    branch = local.body[-1].handlers[0].body
    branch[branch.index(expired)] = ast.If(test=ast.parse("not limit.expired()", mode="eval").body,
                                           body=expired.body[1:], orelse=[])
    local.orelse = original
    timed.orelse = [local]
    inner.body[:0] = ast.parse("""
from target_transport import current_reply
from plugin_ai.store import has_task_owner
""").body
    approval = next(n for n in fn.body if isinstance(n, ast.If) and ast.unparse(n.test).startswith("approval in"))
    fn.body[fn.body.index(approval)] = ast.parse("""
if approval is not None:
    raise _Unsupported('tool approval requires an authorized host')
""").body[0]


def _tool_module(data, name):
    """The SDK supplies real Tool schema validation only for explicit call_tool invocations."""
    tree = ast.parse(data)
    sdk = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module.startswith("pydantic_ai")]
    for node in sdk:
        tree.body.remove(node)
    if name == "tool_risk.py":
        tree.body.insert(1, ast.parse("from __future__ import annotations").body[0])
    if name == "buildin_tools/call_tool.py":
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "call_tool")
        fn.body[1:1] = ast.parse("""
try:
    from pydantic_ai import ModelRetry
    from pydantic_ai.tools import Tool
except ModuleNotFoundError as exc:
    raise _Unsupported("call_tool requires the plugin's PydanticAI dependency") from exc
""").body
        normalize = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_normalize_tool_output")
        normalize.body.insert(0, ast.parse("from pydantic_ai import ToolReturn").body[0])
        bind = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_bind_caller_deps")
        assign = next(n for n in bind.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "eff_bot")
        bind.body[bind.body.index(assign):bind.body.index(assign) + 1] = ast.parse("""
from gsuid_core.ai_core import bind_tool_bot
eff_bot = bind_tool_bot(deps.bot, eff_ev)
""").body
    return _guarded(ast.unparse(tree).encode(), name)


def _guarded(data, name):
    """Bind registry calls and delayed decorators to the originating worker."""
    tree = ast.parse(data)
    start = int(ast.get_docstring(tree) is not None)
    while isinstance(tree.body[start], ast.ImportFrom) and tree.body[start].module == "__future__":
        start += 1
    tree.body[start:start] = ast.parse(
        "from gsuid_core.ai_core import check_active as _check_active, resume as _resume\n"
        "from port_errors import Unsupported as _Unsupported"
    ).body
    if name == "register.py":
        tree.body.insert(start, ast.parse("from gsuid_core.ai_core import check_local_tools as _check_tools").body[0])
    for node in ast.walk(tree):
        if isinstance(node, ast.Await) and (name.startswith("web_search/") or name in (
            "register.py", "startup.py", "trigger_bridge.py", "delivery.py",
            "tool_risk.py", "tool_safety.py", "buildin_tools/call_tool.py",
            "background_tools.py", "async_delivery.py",
            "command_aside/capture.py", "hooks/dispatch.py", "kits/compose.py", "kits/__init__.py",
            "agent_node/semantic_routing.py", "configs/provider_router.py", "meme/filter.py", "meme/selector.py",
            "configs/openai_wire.py", "configs/anthropic_wire.py",
            "migrations/cross_group_isolation_v1.py", "journal/manager.py",
            "rag/base.py", "rag/reranker.py", "control/policy_ring.py",
            "web_http.py", "planning/context.py", "planning/pocket_planner.py", "mcp/bind_command.py",
            "handle_ai.py", "capability_agents/runner.py",
            "buildin_tools/subagent.py", "buildin_tools/self_info.py", "self_cognition.py", "cognition/distill.py",
            "buildin_tools/scheduler.py", "scheduled_task/executor.py", "scheduled_task/startup.py",
            "buildin_tools/approval_tools.py", "buildin_tools/web_search.py", "buildin_tools/web_fetch.py",
            "buildin_tools/skill_tools.py", "buildin_tools/skill_installer.py",
            "proactive/emitter.py", "proactive/policy.py", "proactive/speak.py",
            "heartbeat/decision.py", "heartbeat/inspector.py", "autonomy/micro_arc.py", "autonomy/observer.py",
            "ai_router.py", "context_assembly.py", "persona/homeostasis.py", "persona/presence.py",
            "persona/processor.py", "persona/resource.py", "persona/mood.py", "persona/bundle.py",
            "mcp/utils.py", "multimodal/asr.py", "multimodal/video.py", "multimodal/document.py",
            "multimodal/payload.py", "multimodal/inbound_prepare.py", "web_fetch/url_safety.py",
        )):
            # A stopped callback must not resume into another generation's
            # registry, send its result, or proceed from prepare to execution.
            node.value = ast.Call(func=ast.Name(id="_resume"), args=[node.value], keywords=[])
        if isinstance(node, ast.Try) and (name in (
                "configs/models.py", "cognition/distill.py", "planning/context.py", "mcp/bind_command.py"
        ) or (
                name == "register.py" and isinstance(node.body[0], ast.ImportFrom)
                and node.body[0].module == "gsuid_core.ai_core.configs.ai_config")):
            # Native optional imports catch Exception. A denied host capability
            # must not turn into permission to proceed with registration.
            node.handlers.insert(0, ast.ExceptHandler(
                type=ast.Name(id="_Unsupported"), body=[ast.Raise()]
            ))
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if name == "startup.py" and node.name == "_init_plugin_ai_registers":
            # Only the legacy hooks and the in-process SDK catalog belong to
            # this generation. GsCore's own child processes have no YGL grant.
            remote = node.body[-1]
            if not isinstance(remote, ast.If) or "gsuid_core.runtime_bridge.supervisor" not in ast.unparse(remote.test):
                raise ValueError("native AI worker registration phase changed")
            node.body.pop()
            node.body[:0] = ast.parse("_check_active()\nif not is_ai_enabled(): return").body
        elif name == "register.py" and node.name in ("wrapped_tool", "_call_with_ctx", "_prepare"):
            # A tool can be disabled while its asynchronous permission check runs.
            node.body[:0] = ast.parse("_check_tools()").body
            if node.name == "_prepare":
                # Native predicate failures default to visible. A retired callback
                # or a denied capability cannot grant visibility.
                attempt = next(n for n in node.body if isinstance(n, ast.Try))
                attempt.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        elif name == "gate.py" and node.name == "require_ai_enabled":
            node.body.insert(int(ast.get_docstring(node) is not None), ast.parse("_check_active()").body[0])
            node.body.extend(ast.parse(
                "raise _Unsupported('external AI capabilities require a host backend')"
            ).body)
        elif node.name == "_import_builtin_kits":
            node.body.insert(int(ast.get_docstring(node) is not None), ast.parse("_check_active()").body[0])
        elif node.name == "user_has_active_schedules":
            node.body[1:1] = ast.parse("""
_check_active()
from plugin_ai.store import owner
if user_id != owner().actor:
    raise _Unsupported("foreign schedule query")
""").body
        elif ((node in tree.body and not node.name.startswith("_"))
              or (name == "runtime_bridge/ai_bridge.py" and node.name in (
                  "save_catalog", "remove_plugin", "pop_all", "list_plugins"
              ))
              or node.name in ("_get_current_date", "_invoke")
              or (name in ("configs/provider_router.py", "quota_guard.py") and not node.name.startswith("_"))
              or (name == "tool_safety.py" and isinstance(node, ast.AsyncFunctionDef))
              or (name == "rag/tool_lexical.py" and node.name in ("__init__", "rebuild", "size", "scores"))
              or (name == "rag/shell.py" and node.name in ("_sync", "_async", "__getattr__"))
              or (name == "rag/__init__.py" and node.name == "__getattr__")
              or (name in ("mcp/__init__.py", "multimodal/__init__.py") and node.name == "__getattr__")
              or node.name == "decorator" or (name == "kits/base.py" and node.name == "unregister")
              or (name == "agent_node/tool_scope.py" and node.name == "tool_enabled")):
            if node.name == "execute_guarded_tool":
                _local_execution(node)
            offset = int(ast.get_docstring(node) is not None)
            node.body.insert(offset, ast.parse("_check_active()").body[0])
    return ast.unparse(tree).encode()


def _lazy_exports(data, name, public):
    """Keep native lazy imports for reviewed exports bound to this generation."""
    export_map = next(n for n in ast.parse(data).body if isinstance(n, ast.AnnAssign)
                      and n.target.id == "_EXPORTS")
    exports = ast.literal_eval(export_map.value)
    native = next(ast.literal_eval(n.value) for n in ast.parse(data).body
                  if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "__all__")
    if set(native) != set(public.split()):
        raise ValueError(f"review the exported names in {name}")
    subset = {key: exports[key] for key in native}
    return _guarded(_declarations(data, f"""import importlib
_EXPORTS = {subset!r}
__all__ = list(_EXPORTS)
""", "__getattr__"), name)


def verified_ai():
    # The normal package initializers also install workers and transports.
    # Keep the public imports for the local configuration and name helpers.
    files = {
        "plugin_ai_resources/buildin_tools/__init__.py": (
            b"from .get_time import get_current_date, _get_current_date\n"
            b"from .chart_svg import render_chart_spec\n"
            b"from .call_tool import call_tool\n"
        ),
        "plugin_ai_resources/memory/__init__.py": (
            b"from .config import memory_config\nfrom .scope import ScopeType, make_scope_key\n"
            b"from .observer import ObservationRecord, parse_iso_or_unix_timestamp, observe, get_observation_queue\n"
            b"from .startup import get_ingestion_worker\n"
            b"from .retrieval.dual_route import MemoryContext, dual_route_retrieve\n"
        ),
        "plugin_ai_resources/capability_agents/__init__.py": (
            b"from .registry import CapabilityAgentProfile, register_capability_agent\n"
            b"from .runner import run_capability_agent\n"
            b"from .persistence import (AgentNodeDTO, is_user_profile, get_profile_as_dto, "
            b"get_profile_source, export_all_profiles_as_dto)\n"
        ),
        "plugin_ai_resources/image_understand/__init__.py": b"from .understand import understand_image\n",
    }
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        if name in agent.DIGESTS:
            data = _guarded(agent.build(name, data, _declarations), name)
        elif name == "startup.py":
            # Only the registration phase runs locally. Do not install the
            # upstream startup hooks for model clients, migrations or RAG.
            data = _guarded(_declarations(
                data, "from gsuid_core.ai_core.gate import is_ai_enabled, is_module_loaded",
                "_init_plugin_ai_registers",
            ), name)
        elif name == "tool_risk.py" or name.startswith("buildin_tools/"):
            data = _tool_module(data, name)
        elif name == "autonomy/tools.py":
            data = _guarded(autonomy(data, _declarations), name)
        elif name == "autonomy/observer.py":
            data = _guarded(observer(data, _declarations), name)
        elif name == "evidence/capture.py":
            # The evidence store itself enforces the active private session.
            data = _guarded(data, name)
        elif name == "utils.py":
            data = _guarded(_declarations(data, """import unicodedata
from typing import Optional
from .protocol_text import SILENCE_MARKERS, is_silence_marker
""", "_is_master_user _INVISIBLE_NAME_CHARS _STRIP_UNICODE_CATS sanitize_display_name "
                "_build_relationship_description"), name)
        elif name == "delivery.py":
            data = delivery(data)
        elif name == "memory/scope.py":
            data = _guarded(data, name)
        elif name in memory.DIGESTS or name == "memory/observer.py":
            data = _guarded(memory.build(name, data, _declarations), name)
        elif name == "memory/privacy.py":
            from sayu_build.ai.cognition import privacy

            data = privacy(data)
        elif name.startswith("mcp/"):
            data = catalog_layer(data, name, _declarations, _guarded, _lazy_exports)
        elif name == "control/policy_ring.py":
            tree = ast.parse(data)
            pending = next(n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                           and n.module == "gsuid_core.ai_core.buildin_tools.message_sender")
            parent = next(n for n in ast.walk(tree) if isinstance(n, ast.If) and pending in n.body)
            parent.body = ast.parse(
                "raise _Unsupported('queued delivery requires an authorized image store')"
            ).body
            data = _guarded(ast.unparse(tree), name)
        elif name == "multimodal/__init__.py":
            # Use the same worker-bound codecs as the public image module.
            data = _lazy_exports(data, name, """
transcribe_audio extract_video_frames understand_video extract_document_content extract_frames_ffmpeg
upload_media_to_gemini upload_media_for_task video_bytes_to_openai_content
provider_prefers_binary_image image_bytes_to_provider_part to_provider_image_content adapt_messages_images_for_model
is_gemini_file_uri video_delivery_mode sniff_image_mime guess_image_mime_from_name
unwrap_image_url encode_pil_image decode_data_or_base64_uri bytes_from_inline_image_ref
decode_local_or_inline_image_bytes normalize_inline_image bytes_to_data_uri
""")
        elif name in ("multimodal/gemini_files.py", "multimodal/openai_files.py"):
            data = _guarded(provider_files(data, name, _declarations), name)
        elif name == "capability_agents/registry.py":
            data = _guarded(data, name)
        elif name in persona.DIGESTS or name in ("persona/models.py", "persona/resource.py",
                                                         "persona/settings.py"):
            data = _guarded(persona.build(name, data, _declarations), name)
        elif name == "thinking.py":
            data = _declarations(data, "", "_normalize_thinking_tags ThinkTagSplitter _partial_token_suffix")
        elif name == "trigger_bridge.py":
            data = _guarded(trigger_bridge(data, _declarations), name)
        elif name.startswith("agent_node/") and not name.endswith("__init__.py"):
            data = _node_layer(data, name)
        elif name == "base_prompts.py":
            data = _guarded(_declarations(data, "", """
FRAMEWORK_CORE_CONSTRAINTS framework_constraints join_framework_constraints INBOX_READING_PROTOCOL
"""), name)
        elif name == "prompt_group/catalog.py":
            data = _guarded(message.catalog(data, _declarations), name)
        elif name == "prompt_group/render.py":
            data = _guarded(data, name)
        elif name == "interaction_scaffold.py":
            data = _guarded(message.scaffold(data), name)
        elif name == "agent_errors.py":
            data = _guarded(message.agent_errors(data, _declarations), name)
        elif name == "tool_safety.py":
            data = _guarded(message.tool_safety(data), name)
        elif name == "configs/models.py":
            data = _guarded(model_settings(data, _declarations), name)
        elif name in ("configs/provider_router.py", "quota_guard.py"):
            data = _guarded(data, name)
        elif name == "configs/attribution.py":
            data = _guarded(extension.attribution(data), name)
        elif name == "configs/request_headers.py":
            data = _declarations(data, """from __future__ import annotations
import re, uuid
from collections.abc import Mapping
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.version import __version__
from gsuid_core.utils.path_safety import is_safe_filename
from .provider_config_manager import PROVIDER_MANAGERS, provider_manager
from .attribution import resolve_attribution_settings, split_provider_config_name
""", """
CLIENT_USER_AGENT _HTTP_HEADER_TOKEN_RE RESERVED_SESSION_HEADERS _SESSION_PREFIX
is_valid_header_name validate_session_id_header is_valid_session_header_name
new_session_affinity_id format_session_header_value read_session_id_header
merge_extra_headers normalize_google_genai_headers _extract_extra_headers resolve_model_request_settings __all__
""")
            data = _guarded(extension.request_settings(data), name)
        elif name == "outbound.py":
            data = _guarded(_declarations(data, """from __future__ import annotations
import re
from typing import Match, Iterator, Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from gsuid_core.models import Event
""", """
_RunImageDeliveryState _outbound_image_label _run_image_state ledger_group_key
format_meme_placeholder format_outbound_image_placeholder set_outbound_image_label
get_outbound_image_label reset_outbound_image_label note_run_image_delivered
has_run_delivered_image take_run_image_delivered reset_run_image_delivered
_AT_ID_RE _PLATFORM_ID_RE _MENTION_OPEN _MENTION_CLOSE _MENTION_RE _CQ_AT_RE _DELIVERY_TASK_TITLE_RE
normalize_mention_token is_mention_id iter_mentions sub_mentions strip_mention_tags rewrite_cq_at
_clean_topic_head topic_from_extra remember_outbound_topic proactive_directed_target
""") + b"\n" + self_api.outbound(data, _declarations) + b"\n" + outbound(data, _declarations), name)
        elif name == "agent_run/support.py":
            files["plugin_ai_resources/history_compact.py"] += b"\n" + _declarations(data, "", """
_STALE_CHAT_IMAGE_PRUNE_MARK _is_framework_notice_turn _is_inline_image_item _prune_inline_images_in_parts
_split_history_turns _user_prompt_is_framework _first_real_user_prompt_part
""")
            # Keep support importable without the optional model SDK.
            prune = ast.parse(_declarations(data, "", "prune_stale_chat_images")).body[0]
            prune.body[1:1] = ast.parse("""
try:
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    from ..history_compact import (
        _STALE_CHAT_IMAGE_PRUNE_MARK, _is_framework_notice_turn, _is_inline_image_item,
        _prune_inline_images_in_parts, _split_history_turns,
    )
except ImportError as exc:
    raise _Unsupported("agent message history requires the plugin's PydanticAI dependency") from exc
""").body
            data = _guarded(_declarations(data, """from __future__ import annotations
import re
from typing import Dict, Optional, Literal, Sequence
from gsuid_core.models import Event
from ..control.lines import SCHED_TASK_NOUN_BASE
""" + ast.unparse(prune), """
turn_reply_metadata _capability_exclusive_tool_names TraceKind _MAIN_PERSONA_CREATE_BY
_FAKE_DONE_ACK_LEAD _FAKE_DONE_RE _FAKE_DONE_TASK_NOUN_RE _FAKE_DONE_SELF_MUTATE_RE
_FAKE_DONE_CASUAL_RE _FAKE_DONE_QUESTION_RE _FAKE_DONE_THIRD_SUBJ_RE
_sent_claims_fake_done _claims_fake_done is_unbacked_fake_done
_INTERACTIVE_CREATE_BY _INFLIGHT_PROMISE_RE _claims_inflight_without_backend
tool_output_is_error tool_return_is_hard_error
"""), name)
        elif name == "rag/base.py":
            data = _guarded(_rag_base(data), name)
        elif name == "rag/embedding/static_mmap.py":
            data = _declarations(data, "from dataclasses import dataclass",
                                 "STATIC_MAX_LENGTH KnownStaticModel KNOWN_STATIC_MODELS find_known_static_model")
        elif name in ("rag/embedding/local.py", "rag/embedding/openai.py"):
            data = _provider(data, name.endswith("/local.py"))
        elif name == "configs/ai_config.py":
            data = data.replace(
                b"from gsuid_core.utils.plugins_config.gs_config import GsDivider, StringConfig",
                b"from gsuid_core.utils.plugins_config.gs_config import GsDivider\n"
                b"from gsuid_core.ai_core import AIConfig as StringConfig",
            )
        elif name in ("register.py", "tool_health.py", "entity_index.py", "history_format.py", "time_display.py",
                      "control/outbound_detectors.py", "output_gate.py",
                      "configs/provider_config_manager.py", "configs/task_kinds.py", "persona/speaking_ctx.py",
                      "command_aside/capture.py", "gate.py", "planning/runtime.py", "configs/provider_presets.py",
                      "rag/chunking.py", "rag/sparse.py", "rag/tool_lexical.py", "rag/__init__.py", "rag/shell.py",
                      "rag/embedding_registry.py", "rag/embedding/factory.py",
                      "hooks/registry.py", "hooks/dispatch.py", "kits/base.py",
                      "kits/__init__.py", "kits/compose.py", "kits/registry.py"):
            if name == "hooks/dispatch.py":
                data = extension.guard_callbacks(data)
            data = _guarded(data, name)
        compile(data, name, "exec")
        target = "plugin_ai_resources/" + name
        if "/" in name and not name.startswith("rag/"):
            files[target.rpartition("/")[0] + "/"] = b""
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[target] = notice.encode() + data
    add_service_api(files, _declarations, _guarded)
    add_store_api(files)
    add_approval_api(files, _declarations, _guarded)
    add_host_tools(files, _declarations, _guarded)
    add_media_api(files)
    add_skill_api(files, _declarations, _guarded)
    add_identity_api(files, _guarded)
    conversation.add_conversation_api(files, _declarations, _guarded)
    add_proactive_api(files, _declarations, _guarded)
    add_cognition_api(files)
    add_planning_api(files, _declarations, _guarded)
    add_journal_api(files, _declarations, _guarded)
    add_timeline_api(files, _declarations, _guarded)
    add_ingestion_api(files)
    add_multimodal_api(files, DIGESTS, _declarations, _guarded)
    add_meme_api(files, _declarations, _guarded)
    add_http_api(files, _declarations, _guarded)
    add_discovery_api(files, _declarations, _guarded)
    add_command_api(files, _declarations, _guarded)
    add_delivery_api(files)
    add_content_api(files, DIGESTS, _declarations)
    add_fts_api(files, _declarations, _guarded)
    add_retrieval_api(files, _declarations, _guarded)
    add_lexical_api(files, _declarations, _guarded)
    add_kit_api(files, _declarations, _guarded)
    add_web_api(files, _declarations, _guarded)
    add_wire_api(files, _declarations, _guarded)
    add_bridge_api(files, _declarations, _guarded)
    finalize_tools(files)
    return files
