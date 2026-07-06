"""
脚本名称：MDX 词典关系扁平化与异常路径审计工具
输入：
    1. source_db_path (str): 原始 SQLite 数据库路径（包含 entry 和 paraphrase 两列的 mdx 表）。
    2. target_db_path (str): 重构后的目标 SQLite 数据库路径。
    3. log_path (str): 异常检测日志（死循环、绝对死链）的输出路径。
输出：
    1. 一个全新的 SQLite 数据库：所有的跳转词条（@@@LINK=）均被展平，每个词头直接对应最终的 HTML 释义。
    2. 一个纯文本日志文件：记录了所有引发无限循环的路径以及指向真空的死链路径。
主要作用：
    用于解决词典合并或二次抓取中常见的“跳转嵌套”问题。通过深度优先搜索（DFS）遍历所有重定向链路，
    将“词头 A -> 跳转 B -> 跳转 C -> 最终释义”的链条完全拍平，使词头 A 直接映射到最终释义，
    同时在内存中完成数据去重，并对数据库进行死链与循环引用审计。

    ！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！末尾有更详细的说明！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！
"""

import sqlite3
import time
from collections import defaultdict


def flatten_and_audit(source_db_path, target_db_path, log_path):
    # ---------------- 步骤 1：全量数据加载与清洗 ----------------
    print("⏳ [1/4] 加载全部数据，保留一对多独立行，并进行隐形符号洗刷...")

    # 初始化词典数据结构。由于一个键名（词头）可能对应多行不同的释义，
    # 故使用 defaultdict(list) 以保持一对多的物理结构现状，不提前执行去重操作。
    db_data = defaultdict(list)

    # 初始化大小写映射表。用于抢救因大小写不一致导致的重定向断链。
    # 键为小写化的词头，值为数据库中实际存在的原始大小写词头列表。
    case_map = defaultdict(list)

    # 连接源数据库并读取全部条目
    conn_src = sqlite3.connect(source_db_path)
    cursor_src = conn_src.cursor()
    cursor_src.execute("SELECT entry, paraphrase FROM mdx")

    for row in cursor_src:
        # 过滤掉非法的空记录，防止后续处理抛出空指针异常
        if row[0] is None or row[1] is None:
            continue

        # 核心清洗：剔除词头和释义首尾的换行符、回车符、制表符及常规空格。
        # 消除因物理排版残留的不可见字符对后续字符串匹配造成的干扰。
        entry_clean = str(row[0]).strip('\r\n\t ')
        para_clean = str(row[1]).strip('\r\n\t ')

        # 将清洗后的数据压入内存结构
        db_data[entry_clean].append(para_clean)
        case_map[entry_clean.lower()].append(entry_clean)

    conn_src.close()

    # 提取所有唯一的根键名，计算总量以用于进度输出
    all_root_entries = list(db_data.keys())
    total_entries = len(all_root_entries)
    print(f"✅ 读取完毕！共提取 {total_entries} 个独立的根键。")

    # ---------------- 步骤 2：DFS 链路追踪与长传解析 ----------------
    print("⏳ [2/4] 启动 7步逻辑 DFS 深度寻路与释义提取...")

    # 记忆化缓存（Memoization Dictionary）
    # 格式为 { 词头: (final_html_set, max_depth) }
    # 避免在面对大量同义词交叉跳转时，对相同节点进行重复的拓扑计算。
    memo = {}

    # 审计指标统计字典
    metrics = {
        'cycles_count': 0,  # 检测到的重定向无限死循环次数
        'dead_end_count': 0,  # 检测到的绝对死链次数（指向的词头不存在）
        'total_depth': 0  # 累加的跳转层数，用于计算平均值
    }
    anomaly_logs = []  # 存储异常信息的字符串队列

    def resolve(current_entry, path_list, path_set):
        """
        通过深度优先搜索（DFS）递归解析跳转链条。
        current_entry: 当前正在解析的词头
        path_list: 当前递归栈的有序路径列表（用于日志输出）
        path_set: 当前递归栈的无序集合（用于 O(1) 复杂度检测环路）
        """
        # 检查记忆化缓存，若该词头已计算过，直接返回结果
        if current_entry in memo:
            return memo[current_entry]

        # 环路检测：若当前词头已经存在于当前的递归栈集合中，说明发生了无限死循环重定向
        if current_entry in path_set:
            metrics['cycles_count'] += 1
            # 拼接出清晰的死循环轨迹，如：A -> B -> C -> A
            cycle_route = " -> ".join(path_list + [current_entry])
            anomaly_logs.append(f"[死循环] {cycle_route}")
            return set(), 0

        # 将当前节点压入递归栈，标记已访问
        path_set.add(current_entry)
        path_list.append(current_entry)

        final_htmls = set()  # 存放当前词头追溯到的所有最终实体释义
        max_jump_depth = 0  # 记录当前支线的最大跳转深度

        # 从内存中调出该词头对应的全部一级释义
        paras = db_data.get(current_entry, [])

        # 大小写兼容性重试：若精确匹配未找到释义，转入大小写映射表中寻找
        if not paras:
            lower_entry = current_entry.lower()
            if lower_entry in case_map:
                for real_entry in case_map[lower_entry]:
                    paras.extend(db_data[real_entry])

        # 绝对死链判定：如果经历大小写重试后依然没有任何释义内容，说明该跳转链路指向真空
        if not paras:
            metrics['dead_end_count'] += 1
            anomaly_logs.append(f"[绝对死链] 路径: {' -> '.join(path_list)}")
            # 发生死链，同样需要执行回溯动作，将节点从递归栈中弹出
            path_set.remove(current_entry)
            path_list.pop()
            return set(), 0

        # 开始遍历该词头名下的所有一级释义项
        for p in paras:
            # 判定情况 A：该条目属于跳转指令
            if p.startswith("@@@LINK="):
                # 截取跳转目标，并二次清洗可能产生干扰的尾部空白符
                target = p[8:].strip('\r\n\t ')
                # 递归向下层追溯
                target_htmls, target_depth = resolve(target, path_list, path_set)

                # 将下层追溯到的所有有效实体释义合并入当前集合
                final_htmls.update(target_htmls)
                # 动态更新当前词头的最大跳转层数
                if target_depth + 1 > max_jump_depth:
                    max_jump_depth = target_depth + 1

            # 判定情况 B：该条目为最终的具体实体释义 HTML
            else:
                final_htmls.add(p)  # 直接放入集合中备用

        # 当前节点的所有分支遍历完毕，执行回溯，移出递归栈
        path_set.remove(current_entry)
        path_list.pop()

        # 将计算结果打包写入记忆化字典中，并返回给上层调用者
        result = (final_htmls, max_jump_depth)
        memo[current_entry] = result
        return result

    # 主循环：依次选取数据库中的每一个唯一词头作为起点进行链条展平
    resolved_count = 0
    for root_entry in all_root_entries:
        _, depth = resolve(root_entry, [], set())
        metrics['total_depth'] += depth
        resolved_count += 1
        # 分批输出调试进度，便于监控百万级数据的执行状态
        if resolved_count % 500000 == 0:
            print(f"   已深度提取 {resolved_count} 个根键的最终释义...")

    # ---------------- 步骤 3：数据重组与批量落盘 ----------------
    print("⏳ [3/4] 组织去重，并将根键复制写入新数据库...")

    # 连接目标写库，执行覆盖式表初始化
    conn_target = sqlite3.connect(target_db_path)
    cursor_target = conn_target.cursor()
    cursor_target.execute("DROP TABLE IF EXISTS mdx")
    cursor_target.execute("CREATE TABLE mdx (entry TEXT, paraphrase TEXT)")
    cursor_target.execute("BEGIN TRANSACTION;")

    insert_data = []  # 批量落盘缓冲池

    # 重新遍历词头，读取记忆化字典中的无冲突最终数据
    for root_entry in all_root_entries:
        # 从 memo 中取出的 final_html_set 本身是 Set 结构，
        # 在逻辑上已经自动完成了同一个词头下多条相同释义的去重整合
        final_html_set, _ = memo[root_entry]

        for html in final_html_set:
            if html:
                insert_data.append((root_entry, html))

            # 批量压盘机制：缓冲池达到 100,000 条记录时，执行一次写入，防内存溢出
            if len(insert_data) >= 100000:
                cursor_target.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)
                insert_data = []

    # 补漏写入：清空缓冲池中剩余的末尾尾数记录
    if insert_data:
        cursor_target.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)

    cursor_target.execute("COMMIT;")

    # ---------------- 步骤 4：倒排索引重建与报告导出 ----------------
    print("⏳ [4/4] 正在为新数据库重建高速倒排索引...")
    # 重建具有大小写不敏感特性的精确倒排索引（COLLATE NOCASE），确保后续词典的高速反查性能
    cursor_target.execute("CREATE INDEX IF NOT EXISTS idx_mdx_entry ON mdx (entry COLLATE NOCASE);")
    conn_target.close()

    # 计算全局技术指标
    print("\n" + "=" * 40)
    print("🏆 数据库 7步重构与体检完成！")
    print("=" * 40)
    avg_depth = metrics['total_depth'] / total_entries if total_entries else 0
    print(f"📌 总独立根键数: {total_entries}")
    print(f"📌 平均跳转深度: {avg_depth:.4f} 层 (0表示全是一级直达)")
    print(f"📌 真实斩杀无限死循环: {metrics['cycles_count']} 次")
    print(f"📌 真实查杀无头死链: {metrics['dead_end_count']} 个")

    # 如果在审计过程中发现了数据异常，导出成纯文本日志文件供人类审查
    if anomaly_logs:
        with open(log_path, 'w', encoding='utf-8') as f:
            f.write(f"=== 二十一世纪大词典 真实异常路径追踪日志 ===\n")
            f.write(f"总计死循环: {metrics['cycles_count']} | 总计死链: {metrics['dead_end_count']}\n\n")
            f.write("\n".join(anomaly_logs))
        print(f"📜 真正的死循环和死链路径已导出至: {log_path}，请放心查阅。")
    else:
        print("🎉 恭喜！完美匹配！未发现任何死链与死循环！")


# ================= 启动区 =================
if __name__ == "__main__":
    SOURCE_DB = "The 21st Century Unabridged English-Chinese Dictionary.db"
    TARGET_DB = "full_dict_without_link.db"
    LOG_FILE = "mdx_cleaner_anomaly.log"

    start_time = time.time()
    flatten_and_audit(SOURCE_DB, TARGET_DB, LOG_FILE)
    print(f"\n⏱️ 脚本总耗时: {round(time.time() - start_time, 2)} 秒")


'''
代码整体执行逻辑与细节说明

该脚本的主要任务是将 MDX 词典数据库中的多级跳转指令（@@@LINK=）扁平化，使每一个词头直接对应最终的实体释义，并在处理过程中检测并记录数据结构中的循环引用与死链。

整体流程分为四个阶段，具体逻辑拆解如下：

一、 内存初始化与数据读取
此阶段负责将源数据库的数据读入内存，并完成基础的字符清理。
1. 构建数据结构：
   - 初始化 db_data (字典)：用于存储词头到释义的映射。由于一个词头可能存在多条释义，值类型设为 list 以保留物理表中的一对多关系，暂不做去重。
   - 初始化 case_map (字典)：用于存储全小写词头到原始词头的映射，供后续处理大小写不匹配的跳转时调用。
2. 读取与清洗：
   - 遍历 mdx 表的所有行。遇到空值跳过。
   - 对读取出的 entry 和 paraphrase 执行 .strip('\r\n\t ')，截除首尾的换行符、回车符、制表符及常规空格，以消除隐形符号对后续比对的干扰。
3. 状态记录：
   - 将清洗后的键值对分别压入 db_data 和 case_map。
   - 提取所有去重后的独立词头列表 all_root_entries，作为后续遍历的基准范围。

二、 跳转链路遍历与解析 (DFS)
此阶段利用深度优先搜索（DFS）算法，逐一追踪每个词头的跳转路径，直到获取最终的 HTML 实体释义。
1. 上下文变量初始化：
   - memo：记忆化字典，缓存已完全解析的词头及其最终释义集合。
   - metrics 与 anomaly_logs：用于记录死循环次数、死链次数及具体路径。
2. resolve 递归函数逻辑：
   - 缓存查验：每次调用时，先查询当前词头是否在 memo 中。若存在，直接返回缓存结果。
   - 环路检测：判断当前词头已存在于当前递归路径集合 path_set 中。若存在，判定为发生死循环，记录日志后直接返回空集合并终止当前分支。
   - 节点入栈：将当前词头加入 path_list（用于日志打印）和 path_set（用于状态判定）。
   - 释义获取与退避匹配：
     - 尝试从 db_data 获取该词头的一级释义。
     - 若未获取到，将词头转为全小写，在 case_map 中查找并获取对应的释义。
     - 若退避匹配后依然为空，判定为绝对死链，记录日志，执行节点出栈操作，返回空集合。
   - 递归展开：遍历获取到的所有一级释义项：
     - 若以 @@@LINK= 开头：截取等号后的字符串并清理首尾空白，将其作为目标词头，递归调用 resolve。将返回的底层释义集合合并到当前词头的最终集合中，并更新最大跳转深度。
     - 若不以 @@@LINK= 开头：判定为最终释义，直接加入当前词头的最终集合。
   - 节点出栈与缓存：遍历结束后，将当前词头从 path_list 和 path_set 移除。将计算得到的最终释义集合写入 memo，并返回给上一层。
3. 全局遍历：
   - 循环调用 resolve 函数处理 all_root_entries 中的所有根词头。

三、 数据重组与批量落盘
此阶段将内存中拍平后的数据写入新的 SQLite 数据库中。
1. 表结构初始化：
   - 连接目标数据库，执行 DROP TABLE 与 CREATE TABLE，确保目标库为清空状态，随后开启数据库事务（BEGIN TRANSACTION）。
2. 内存释义抽取与去重：
   - 遍历 all_root_entries，从 memo 中读取每个词头对应的 final_html_set。
   - 由于 final_html_set 采用了 Python 的 set 数据结构，同一个词头名下，内容完全相同的释义在此处天然完成了去重。
3. 缓冲写入机制：
   - 将词头与释义配对存入 insert_data 列表。
   - 当 insert_data 长度达到 100,000 时，执行 executemany 批量插入，并清空列表释放内存。
   - 遍历结束后，将列表中剩余的数据写入，并执行 COMMIT 提交事务。

四、 索引重建与日志生成
1. 构建索引：
   - 对新数据库的 entry 列执行 CREATE INDEX 操作，并附加 COLLATE NOCASE 属性，以支持大小写不敏感的查询检索。
2. 导出审计报告：
   - 在控制台打印基础统计数据（总键数、平均跳转深度等）。
   - 检查 anomaly_logs 列表。若存在记录，则在同级目录下生成纯文本日志文件，输出所有引发死循环和指向死链的完整链路。
'''