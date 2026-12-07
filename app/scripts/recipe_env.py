"""打印某条配方需要的夹具环境变量（KEY=VALUE，空格分隔），供运行器起夹具服务前使用。
用法：python3 recipe_env.py <编号> <配方文件…>
      python3 recipe_env.py --server <编号> <配方文件…>   需要起夹具服务（会打开浏览器）时退出码 0，否则 1"""
import json, sys

args = sys.argv[1:]
server_mode = args[:1] == ["--server"]
if server_mode:
    args = args[1:]
rid, files = args[0], args[1:]
for f in files:
    for r in json.load(open(f, encoding="utf-8"))["recipes"]:
        if r["id"] == rid:
            if server_mode:
                sys.exit(1 if r.get("platform") in ("macos", "real-api", "blocked", "na-candidate") else 0)
            env = r.get("fixture_env", {})
            bad = [k for k, v in env.items() if not k.replace("_", "").isalnum() or " " in str(v)]
            if bad:
                sys.exit(f"配方 {rid} 的 fixture_env 含非法项：{bad}")
            print(" ".join(f"{k}={v}" for k, v in env.items()))
            sys.exit(0)
