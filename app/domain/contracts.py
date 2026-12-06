PROFILE = {
    "title": "晚汀独立影院·电影社候补席位",
    "summary": "晚汀电影社把临时退回的座位按入队时间、社员近期偏好和片目去重交给下一位合适会员。",
    "direction": "候补席位推荐与占位",
    "object": "影迷候补单与同片异场临时座位",
    "outcome": "避免重复看片的限时认领单",
    "workflow": [
        "15:00 场务录入三个放映厅仍可分配的座位、片目和开场分钟。",
        "15:10 社员申报最多两人、无障碍要求与可到场时段。",
        "15:20 系统优先使用较早候补记录，并按社员近期到场偏好平衡相近入队单。",
        "15:25 同片已看过或已锁其他场次的社员跳过本次推荐。",
        "16:00 场务留出一个限时席位，发给候补社员本人确认。",
        "16:15 超时席位恢复，剧场交班单核验已认领人数与可分配余量。",
    ],
}
RECORDS = [
    {"id": "WT-noon", "kind": "screening", "film": "sea-cards", "title": "潮线信片午场",
     "genres": ["documentary", "coast"], "start": 460, "seats": 2, "accessible": 1},
    {"id": "WT-evening", "kind": "screening", "film": "sea-cards", "title": "潮线信片晚场",
     "genres": ["documentary", "coast"], "start": 510, "seats": 3, "accessible": 1},
    {"id": "WT-roof", "kind": "screening", "film": "roof-chorus", "title": "屋脊合唱",
     "genres": ["music", "urban"], "start": 480, "seats": 4, "accessible": 0},
    {"id": "WT-Q01", "kind": "waiting", "member": "demo-viewer", "joined": 315,
     "size": 1, "access": 1, "from": 430, "until": 520,
     "history": [{"film": "tide-letters", "genres": ["coast", "documentary"], "minute": 290}]},
    {"id": "WT-Q02", "kind": "waiting", "member": "lin-club", "joined": 308,
     "size": 2, "access": 0, "from": 450, "until": 490, "history": []},
    {"id": "WT-Q03", "kind": "waiting", "member": "mao-club", "joined": 300,
     "size": 1, "access": 0, "from": 390, "until": 540,
     "history": [{"film": "sea-cards", "genres": ["coast", "documentary"], "minute": 208}]},
]
POLICY = {"wait_weight": 0.6, "affinity_weight": 0.4, "hold_minutes": 12, "cooloff": 180}
OTHER_POLICY = {**POLICY, "wait_weight": 1.0, "affinity_weight": 0.0}
COMMANDS = {"allocate_hold": "为当前候补首位暂锁座位", "claim_hold": "由候补社员认领本人暂留座位",
            "decline_hold": "由社员释放本人暂留座位"}
DEMOS = [
    ({"screening": "WT-noon", "minute": 414}, "WT-Q01"),
    ({"screening": "WT-roof", "minute": 421}, "WT-Q03"),
    ({"screening": "WT-noon", "minute": 460}, None),
]

VIEWER_COMMANDS = {"claim_hold", "decline_hold"}
