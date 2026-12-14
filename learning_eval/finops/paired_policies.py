"""按公开调查口径设置数值校验，不访问工单的参数、编号或评分函数。"""


def constraints_for(family):
    def rule(signal, day, base, op, percent):
        return dict(signal=signal, day=day, base=base, op=op, percent=percent)

    def group(cause, rules, mode="all"):
        return dict(cause=cause, rules=rules, mode=mode)

    if family == "idle":
        return [
            group("idle_scale", [rule("replicas",0,1,">",0),rule("cpu_cores",0,1,"<=",10)]),
            group("not_idle", [rule("replicas",0,1,"<=",0),rule("cpu_cores",0,1,">",10)],"any"),
        ]
    if family == "load":
        return [group("load_up",[rule("cpu_cores",0,1,">=",20)]),
                group("load_flat",[rule("cpu_cores",0,1,"<",20)])]
    if family == "season":
        weeks = (7,14,21,28)
        return [
            group("recurring",[rule("cpu",d,0,op,pct) for d in weeks for op,pct in ((">=",-5),("<=",5))]),
            group("isolated",[rule("cpu",d,0,"<",-10) for d in weeks]),
        ]
    return []
