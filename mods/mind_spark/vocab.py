"""供 CC-11 register(**spec) 与 scan_history 使用的字面线索，不顺延。"""

NEAR_TIME = ('今天下午', '今天上午', '今天晚上', '今晚', '明早', '明天', '明晚',
             '午后', '下午', '中午', '待会', '等会', '一会儿', '过会儿', '稍后',
             '小时后', '分钟后', '下班后', '马上要')
PLAN = ('我打算', '我计划', '我准备', '我要去', '我得去', '我约了', '安排了',
        '要开会', '有个汇报', '要汇报', '要面试', '要考试', '要出门', '要去医院')
INTERRUPTION = ('我先去', '我先忙', '先不聊', '有事先走', '临时有事', '回来再聊',
                '回来再说', '回头接着聊', '晚点继续', '晚点再聊', '先挂了')

RULE_SPECS = tuple(
    {'rule_id': f'mind_spark_{name}', 'keywords': words, 'carry_turns': 0}
    for name, words in (('time', NEAR_TIME), ('plan', PLAN), ('break', INTERRUPTION))
)
RULE_IDS = frozenset(spec['rule_id'] for spec in RULE_SPECS)
