"""统一工具契约入口：签名生成 Schema，同一模型在 invoke 前检查参数。

这里只定义输入形状和静态边界。授权、真实 ID、版本和按 action 的业务前提
仍由原服务检查；不能把通过 Pydantic 当成已经允许写入。
"""
from copy import deepcopy
import re
from typing import Annotated, get_args

from langchain_core.tools import StructuredTool, tool as langchain_tool
from pydantic import BaseModel, ConfigDict, Field, create_model, field_validator
from pydantic_core import PydanticCustomError


def normalize_model_tool_call(call):
    """仅规范无歧义的模型序列化差异；业务边界和权限仍由原工具核验。"""
    args = call.get('args')
    if not isinstance(args, dict):
        return call
    if call.get('name') == 'study_plan':
        revision = args.get('expected_revision')
        if isinstance(revision, str) and re.fullmatch(r'0|[1-9][0-9]{0,17}', revision):
            return {**call, 'args': {**args, 'expected_revision': int(revision)}}
        return call
    if call.get('name') != 'practice_records':
        return call
    if args.get('action') == 'create':
        # 旧模型会把 list 专有的可选筛选条件随建题请求一起序列化。
        empty = {key for key, placeholder in (('topics_exact', []), ('filter_status', ''))
                 if key in args and args[key] == placeholder}
        if empty:
            return {**call, 'args': {key: value for key, value in args.items() if key not in empty}}
        return call
    if args.get('action') != 'assess':
        return call
    score = args.get('score')
    if not isinstance(score, str) or not re.fullmatch(r'\d{1,3}(?:\.\d{1,3})?', score.strip()):
        return call
    value = float(score.strip())
    if not 0 <= value <= 100:
        return call
    return {**call, 'args': {**args, 'score': value}}


class TaskToolGrant(BaseModel):
    """只缩小本角色已配置能力；action工具必须声明本次真正需要的动作。"""
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(min_length=1, max_length=100)
    actions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=40)


# 编号、选项和分页沿用业务边界；正文和检索文字保留完整输入。
BOUNDS = {
    'write_note': {'title': {'max_length': 200}},
    'inspect_image': {'question': {'min_length': 1}},
    'practice_records': {
        'topic': {'max_length': 200}, 'score': {'ge': 0, 'le': 100},
        'limit': {'ge': 1, 'le': 100}, 'offset': {'ge': 0, 'le': 2**63-1},
        'topics_exact': {'min_length': 1, 'max_length': 50}},
    'learning_records': {'topic': {'max_length': 200},
        'limit': {'ge': 1, 'le': 100}, 'offset': {'ge': 0, 'le': 2**63-1},
        'record_id': {'ge': 1, 'le': 2**63-1}, 'topics_exact': {'min_length': 1, 'max_length': 50}},
    'record_search': {'limit': {'ge': 1, 'le': 10}},
    'study_plan': {'stage_index': {'ge': 0}, 'expected_revision': {'ge': 0},
        'options': {'max_length': 20}},
    'knowledge_search': {'query': {'min_length': 1}},
    'knowledge_read': {'start': {'ge': 0}},
    'document_read': {'start': {'ge': 0}},
    'task_board': {'title': {'max_length': 200}, 'due': {'max_length': 100}},
    'document_formula_read': {'bbox': {'min_length': 4, 'max_length': 4}},
    'start_task': {'task': {'min_length': 1}, 'expected_output': {'min_length': 1}, 'skill_id': {'max_length': 64}},
    'submit_task_result': {'summary': {'min_length': 1}},
}


def _rectangle(cls, value):
    if value is not None and (value[2] <= value[0] or value[3] <= value[1]):
        raise PydanticCustomError('invalid_rectangle', 'bbox须为[x0,y0,x1,y1]且x1>x0、y1>y0')
    return value


class ContractTool(StructuredTool):
    """框架对零参数工具有快捷路径；在快捷路径之前也检查完整参数对象。"""

    @property
    def tool_call_schema(self):
        # LangChain生成公开子模型时会丢弃extra配置；保留其注入参数过滤，补回契约。
        public = super().tool_call_schema
        schema = public if isinstance(public, dict) else public.model_json_schema()
        return {**schema, 'additionalProperties': False}

    def _to_args_and_kwargs(self, tool_input, tool_call_id):
        self.get_input_schema().model_validate(tool_input)
        return super()._to_args_and_kwargs(tool_input, tool_call_id)


def _tighten(item):
    """保留 LangChain 签名/描述/默认值，只加强同一个输入模型。"""
    base = item.get_input_schema()
    if set(BOUNDS.get(item.name, {})) - base.model_fields.keys():
        raise TypeError('工具边界定义与签名不同步: ' + item.name)
    fields = {}
    for name, original in base.model_fields.items():
        field = deepcopy(original)
        limits = {}
        # update只替换笔记正文，title虽为历史必传参数，却允许留空。
        if field.annotation is str and field.is_required() and (item.name, name) != ('write_note', 'title'):
            limits.update(min_length=1, pattern=r'\S')
        if name == 'operation_key':
            limits['max_length'] = 120
        if name in ('start_time', 'end_time'):
            limits['max_length'] = 80
        if name in ('topics_exact', 'options', 'tool_call_ids', 'task_ids', 'resolves', 'depends_on'):
            member = Annotated[str, Field(min_length=1, max_length=200, pattern=r'\S')]
            field.annotation = list[member] | None if type(None) in get_args(field.annotation) else list[member]
        limits.update(BOUNDS.get(item.name, {}).get(name, {}))
        field.metadata.extend(Field(**limits).metadata)
        fields[name] = (field.annotation, field)
    config = ConfigDict(**{**base.model_config, 'strict': True, 'extra': 'forbid', 'allow_inf_nan': False})
    validators = {'rectangle': field_validator('bbox')(_rectangle)} if item.name == 'document_formula_read' else {}
    item.args_schema = create_model(base.__name__, __base__=base, __config__=config,
                                   __validators__=validators, **fields)
    return ContractTool(**{name: getattr(item, name) for name in type(item).model_fields})


def tool(*args, **kwargs):
    """与 @tool / @tool('name') 用法一致，所有注册入口共享严格模式。"""
    result = langchain_tool(*args, **kwargs)
    if hasattr(result, 'get_input_schema'):
        return _tighten(result)
    return lambda function: _tighten(result(function))
