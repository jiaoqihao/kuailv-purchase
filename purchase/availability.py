"""两种选购引擎共用的规格行库存与限购标记。"""
import re
from .packing import clean

LIMIT = re.compile(r"(?:仅剩|剩余|库存|限购|最多可买|可购)\s*([0-9]{1,5})\s*(?:件|份|箱|包|袋|瓶|盒|桶|组|板|筐|支|罐|个)(?:装)?$")


def stock_limit(nodes, spec_index, width):
    """同一规格行右侧角标。区分真实库存、特价限量和相邻规格的余量。"""
    if spec_index not in nodes:
        return None
    _, bounds = nodes[spec_index]
    sy = (bounds[1]+bounds[3])//2
    values = []
    for i,(text,box) in nodes.items():
        match = LIMIT.fullmatch(clean(text))
        if not match or box[0]<width*.59:
            continue
        dy=(box[1]+box[3])//2-sy
        if -width*.082 <= dy <= width*.03:
            values.append((int(match[1]),i))
    if len(values)!=1:
        return None
    count,i=values[0]
    return {"limit":count, "node":i, "text":nodes[i][0]}


def row_limit(frame, index):
    item = stock_limit({i:(n.text,n.bounds) for i,n in enumerate(frame.nodes)},index,frame.width)
    return item["limit"] if item else None
