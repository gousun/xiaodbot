# -*- coding: utf-8 -*-
import json, time, torch
from laya import Router

DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
print("[smoke] torch", torch.__version__, "cuda_available", torch.cuda.is_available())
if DEVICE == "cuda":
    print("[smoke] gpu", torch.cuda.get_device_name(0))

t0 = time.time()
router = Router(device=DEVICE)
router.preload(["multilingual"])
print("[smoke] load_ms", round((time.time() - t0) * 1000))

questions = {
    "bucket": {
        "type": "choice",
        "instructions": "这句话最接近哪一类记忆？",
        "criteria": {
            "greeting": "打招呼、寒暄、你好、再见",
            "emotion": "情绪、心情、感受、疲惫、开心",
            "move": "让它移动：前进、后退、左转、右转、停下",
            "arm": "手臂动作：抬手、挥手、外展、上下摆",
            "ask": "询问信息或知识，想知道某件事",
            "chitchat": "其它闲聊内容",
        },
    },
    "need_agent": {
        "type": "noul",
        "instructions": "这条输入是否超出已有记忆、需要创建新记忆或新动作？",
    },
}

for text in ["你好呀，今天心情不太好", "往前开一点然后左转", "挥手跟我打个招呼"]:
    t = time.time()
    r = router.predict(text, questions)
    dt = (time.time() - t) * 1000
    print("---- input:", text)
    print("   routing:", r["routing"])
    print("   answers:", json.dumps(r["answers"], ensure_ascii=False))
    print("   latency_ms:", round(dt, 1))
