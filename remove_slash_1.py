"""
脚本名称：基于正则表达式的词典键名清洗与数据合并工具
输入：
    1. source_db_path (str): 输入的 SQLite 数据库路径（包含 entry 和 paraphrase 两列）。
    2. target_db_path (str): 输出的清洗后 SQLite 数据库路径。
    3. log_csv_path (str): 记录键名修改前后对照关系的 CSV 审计日志路径。
输出：
    1. 一个全新的 SQLite 数据库：去除了指定非字母数字夹杂的斜杠，且相同键名下的释义行已完成去重合并。
    2. 一个带有 UTF-8 BOM 的 CSV 文件：记录了所有发生修改的原始垃圾键名与清洗后 clean 键名的对照表。
主要作用：
    用于解决词典数据中因前期分词错误或排版残留导致的“带斜杠垃圾键名”（如将`[俚语]`误录为`[/俚语/]`）问题。
    利用预编译正则表达式，在不破坏正常英文复合词/缩写（如 and/or）的前提下，精确定位并剔除结构性冲突的斜杠符号。
    同时在内存中利用集合（Set）结构实现相同键名下的释义合并与去重，最终分批落盘并重建索引。

        ！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！末尾有更详细的说明！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！

"""

import sqlite3
import time
import re
import csv
from collections import defaultdict


def clean_keys(source_db_path, target_db_path, log_csv_path):
    print("⏳ [1/3] 正在载入数据库，准备执行智能键名清洗与合并...")

    # 打开源数据库连接（只读模式读取原始条目）
    conn_src = sqlite3.connect(source_db_path)
    cursor_src = conn_src.cursor()

    # 创建并初始化目标数据库连接
    conn_tgt = sqlite3.connect(target_db_path)
    cursor_tgt = conn_tgt.cursor()
    # 如果目标表已存在则覆盖删除，随后建立标准的双列 mdx 表结构
    cursor_tgt.execute("DROP TABLE IF EXISTS mdx")
    cursor_tgt.execute("CREATE TABLE mdx (entry TEXT, paraphrase TEXT)")
    # 开启显式事务，将大规模插入操作转为内存缓冲提交，提高磁盘写入效率
    cursor_tgt.execute("BEGIN TRANSACTION;")

    # 执行全表扫描查询
    cursor_src.execute("SELECT entry, paraphrase FROM mdx")

    # 初始化聚合字典，值类型为 set（集合），用于在内存中自动合并同名键并去除绝对重复释义
    merged_data = defaultdict(set)

    # 统计指标字典，用于最后输出控制台战报
    metrics = {'total_read': 0, 'slashes_removed': 0, 'unique_keys_fixed': 0}

    # 预编译正则表达式：匹配满足以下两个条件之一的斜杠（/）：
    # 1. (?<![a-zA-Z0-9])/ -> 斜杠左边不是字母也不是数字
    # 2. /(?![a-zA-Z0-9])  -> 斜杠右边不是字母也不是数字
    # 该机制可以有效避开常规英文词汇内部的斜杠（如 A/B 结构），专杀结构错乱、独立存在的斜杠（如 [/A/]）
    slash_pattern = re.compile(r'(?<![a-zA-Z0-9])/|/(?![a-zA-Z0-9])')

    # 用于记录已经写入过 CSV 审计日志的原始垃圾键名，防止因为一个键名有多行释义而产生重复的日志行
    logged_keys = set()

    print("⏳ [2/3] 正在逐行扫描清洗键名，并实时生成审计表格...")

    # 开启 CSV 审计日志文件的流式写入（使用 utf-8-sig 编码防止 Excel 打开时中文出现乱码）
    with open(log_csv_path, 'w', encoding='utf-8-sig', newline='') as f_csv:
        # 开启 csv.QUOTE_ALL 确保所有提取文本均被双引号包裹，防止 HTML 源码中的特殊符号破坏 CSV 的列结构
        csv_writer = csv.writer(f_csv, quoting=csv.QUOTE_ALL)
        # 写入表格的首行表头
        csv_writer.writerow(["原始垃圾键名 (Original)", "清洗后的干净键名 (Cleaned)"])

        # 迭代读取源数据库的数据行
        for row in cursor_src:
            entry = str(row[0])
            para = str(row[1])
            metrics['total_read'] += 1

            # 快速检测：若键名中包含斜杠，则切入正则表达式清洗逻辑
            if '/' in entry:
                # 使用预编译好的正则规则，将命中匹配的斜杠替换为空字符串（即直接剔除）
                new_entry = slash_pattern.sub('', entry)

                # 如果清洗后的键名与原始键名不同，说明成功执行了符号剔除
                if new_entry != entry:
                    metrics['slashes_removed'] += 1

                    # 唯一性日志判定：如果这个原始垃圾键名在本次运行中第一次被修改
                    if entry not in logged_keys:
                        # 写入 CSV 变更行，用于后续在 Excel 中人工复核
                        csv_writer.writerow([entry, new_entry])
                        logged_keys.add(entry)
                        metrics['unique_keys_fixed'] += 1

                    entry = new_entry  # 覆盖当前变量，替换为清洗后干净的键名

            # 核心内存收编：不论该行数据是否发生键名修改，最终都以 entry 作为键，
            # 将其实体释义放入 set 集合中。若 entry 相同，释义会自动聚拢并在集合内去重。
            merged_data[entry].add(para)

    print("⏳ [3/3] 键名清洗与合并完成！正在将重组后的数据写入新库...")

    insert_data = []  # 写库落盘缓冲池

    # 遍历内存中去重、合并完毕的数据集
    for entry, paras in merged_data.items():
        for p in paras:
            insert_data.append((entry, p))

            # 分批控阀：当落盘缓冲池达到 100,000 条记录时，执行一次批量物理写入
            if len(insert_data) >= 100000:
                cursor_tgt.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)
                insert_data = []  # 写入后清空缓冲池，释放物理内存

    # 尾数清理：将缓冲池中剩余最后不足 10 万条的数据全部追加存入目标数据库
    if insert_data:
        cursor_tgt.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)

    # 提交最终的目标库物理事务
    cursor_tgt.execute("COMMIT;")

    print("⏳ 正在为新数据库重建底层索引...")
    # 重新在 entry 列上建立不区分大小写（COLLATE NOCASE）的数据库精确索引，保证词典前端的查词检索性能
    cursor_tgt.execute("CREATE INDEX IF NOT EXISTS idx_mdx_entry ON mdx (entry COLLATE NOCASE);")

    # 关闭物理通道
    conn_src.close()
    conn_tgt.close()

    # 控制台打印最终技术战报
    print("\n" + "=" * 40)
    print("🏆 智能键名清洗与合并完成！")
    print("=" * 40)
    print(f"📌 扫描总行数: {metrics['total_read']}")
    print(f"📌 总计修复乱码次数: {metrics['slashes_removed']} 次")
    print(f"📌 修复的独立乱码键名数: {metrics['unique_keys_fixed']} 个")
    print(f"📌 合并后的终极独立词头数: {len(merged_data)}")
    print(f"📊 【键名修改审计表】已导出至: {log_csv_path}")
    print(f"   💡 提示: 请直接用 Excel 或 WPS 双击打开审查！")


# ================= 启动区 =================
if __name__ == "__main__":
    SOURCE_DB = "full_dict_semantic_cleaned.db"
    TARGET_DB = "full_dict_slash_removed_1.db"
    LOG_CSV = "slash_removed_1_audit.csv"

    start_time = time.time()
    clean_keys(SOURCE_DB, TARGET_DB, LOG_CSV)
    print(f"\n⏱️ 脚本总耗时: {round(time.time() - start_time, 2)} 秒")

'''
代码整体执行逻辑与细节说明

该脚本的主要任务是解决词典键名（词头）中由于分词错误、代码拼接残留而导致的物理斜杠乱码现象。脚本利用带有前后断言的正则表达式精确定位异常符号，剔除无效斜杠，同时在内存中实现“同名键合流”与“释义自适应去重”，最终将数据重组并落盘。

整体流程分为四个阶段，具体逻辑拆解如下：

一、 内存初始化与条件编译
此阶段负责铺设内存缓冲区并建立正则识别边界。
1. 初始化写库表结构：连接目标数据库，对目标表 mdx 执行重置创建（DROP 与 CREATE），并隐式声明 BEGIN TRANSACTION，建立内存批量落盘的前置通道。
2. 构造聚合容器：初始化类型为 defaultdict(set) 的 merged_data 字典。此结构可在后续循环中将同一个键名对应的多行释义直接收编至同一个 Python Set 内，从底层天然完成字面意义上的物理去重与条目合流。
3. 预编译条件正则：编译 slash_pattern = re.compile(r'(?<![a-zA-Z0-9])/|/(?![a-zA-Z0-9])')。该规则利用逆向否定断言（?<!）与正向否定断言（?!）锁定了斜杠两侧至少有一侧不是英文非字符数字的物理状态。这一设计能在剔除如 `[/俚语/]` 中的多余结构斜杠时，完美避开正常符合排版规范的英文内部斜杠（如 and/or、A/B）。

二、 键名智能清洗与去重流式循环
该模块是清洗的核心，对源数据库进行单向流式遍历，实现符号净化与数据归流。
1. 流式遍历与符号前置拦截：逐行提取源数据库的 entry 和 paraphrase，累加扫描计数器。利用 if '/' in entry 启动高速拦截，非斜杠条目直接跳过正则匹配，降低不必要的 CPU 计算负载。
2. 正则子串替换与去重审计：当条目命中斜杠拦截时，调用子串替换方法 slash_pattern.sub('', entry)。若替换后的 new_entry 与原始 entry 发生物理字面分歧，则判定为有效净化。
3. 日志查重控制：引入内存缓存 logged_keys（集合）。若当前被清洗的原始垃圾键名是首次触发修改，则触发 csv_writer.writerow 将其写入 CSV 对照表中，并将该键存入 logged_keys。此机制保证了对于一个拥有几十行释义的同名垃圾词头，在审计日志中仅留下一行标准的历史更正记录，杜绝了 CSV 的数据冗余。
4. 键名覆盖与内存归纳：将清洗出的干净键名（或原本就健康的键名）统一作为 merged_data 容器的主键，通过 .add(para) 方法将对应的具体 HTML 释义追加压入集合内部。

三、 重组数据集的分批落盘机制
此阶段负责将内存中合并、净化完毕的干净数据集重新写回物理硬盘。
1. 嵌套循环展开：通过双层循环对 merged_data 进行迭代。外层提取唯一的干净词头，内层遍历该词头下经过 Set 去重合并后的所有实体 HTML 释义。
2. 缓冲池控阀设计：将配对后的（entry, html）元组追加至临时列表 insert_data。当 insert_data 的长度达到 100,000 条的硬件阈值时，自动调用底层内核的 executemany 进行一次性物理落盘，随后直接置空列表。该机制在处理百万量级的高密度字典数据时，能防止内存发生线性暴涨与 OOM（内存溢出）崩溃。
3. 补充提交：循环终止后，将缓冲池中剩余的不足 10 万条的残余行统一打包执行写入，随后执行 COMMIT 命令，关闭事务。

四、 底层倒排索引重建与报告输出
1. 重建 NOCASE 倒排索引：数据完全落盘后，通过物理引擎执行 CREATE INDEX。在 mdx 表的 entry 字段上建立全新的唯一方向索引，并显式附加 COLLATE NOCASE（大小写不敏感）属性。该步骤确保了在二次封包（如转换打包为 MdxBuilder 兼容文件）以及后续词典软件端调用时，系统拥有最高效率的倒排索引检索机制。
2. 技术报告生成：计算全库扫描行数、修复乱码总次数、独立乱码键名修复总数、以及最终合流后的纯净词头总量，并在控制台输出可视化日志信息。
'''