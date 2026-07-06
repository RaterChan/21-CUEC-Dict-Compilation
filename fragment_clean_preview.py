"""
脚本名称：基于无序碎片集合真子集判定的词典重复探测工具（只读审计版）
输入：
    1. source_db_path (str): 输入的 SQLite 数据库路径（包含 entry 和 paraphrase 两列）。
    2. log_csv_path (str): 记录探测到的子集与母体对照关系的 CSV 审计日志路径。
输出：
    1. 一个带有 UTF-8 BOM 的 CSV 文件：包含键名、将被淘汰的子集解析文字与原 HTML、以及包容它的母体解析文字与原 HTML。
主要作用：
    用于检测同一词头名下因排版穿插、文本打断或释义项“插队”导致的隐蔽重复数据（如长释义中插入了方言标注或例句，导致短释义在字面上不连贯）。
    利用 BeautifulSoup 的标签切分特性将 HTML 源码粉碎为离散的纯文本碎片集合（Set），
    通过数学真子集关系判定（issubset）检测包容关系，在不改变任何数据库实体数据的前提下，生成全量核查报告。

！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！末尾有更详细的说明！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！

"""

import sqlite3
import time
import csv
from bs4 import BeautifulSoup


def parse_html_to_fragments(html_content):
    """
    核心剥离器：将 HTML 敲碎为纯文本碎片。
    作用：利用 HTML 标签作为天然边界，将完整的排版源码切分为一个个独立的离散文本块。
    返回：(fragments_set, readable_text) -> (碎片集合, 竖线拼接的阅读文本)
    """
    # 快速前置判定：若文本不含任何 HTML 标签，直接返回单元素集合与去空字符串
    if '<' not in html_content and '>' not in html_content:
        clean = html_content.strip()
        return set([clean]), clean

    try:
        # 使用 lxml 解析器建立 DOM 树结构
        soup = BeautifulSoup(html_content, "lxml")

        # stripped_strings 生成器自动提取所有非空文本节点，并剔除每个节点首尾的不可见空白字符。
        # 将这些独立文字块转换为有序列表保存，用以保留原有的排版展现顺序
        fragments_list = list(soup.stripped_strings)

        # 核心转换：将列表转换为 Python 集合（Set）。
        # 该动作用于消除可能存在的完全相同文本碎片的干扰，并为后续的高速数学子集运算做准备
        fragments_set = set(fragments_list)

        # 使用 " | " 作为分隔符将有序文字块拼接，便于人类在电子表格中排查被打断的文本边界
        readable_text = " | ".join(fragments_list)

        return fragments_set, readable_text
    except Exception:
        # 异常退避机制：若解析异常，将原始 HTML 视作单一文本碎片返回，确保主进程不中断
        return set([html_content]), html_content


def audit_fragment_subsets(source_db_path, log_csv_path):
    print("⏳ [1/2] 正在连接数据库，准备启动【碎片化集合】只读探测雷达...")

    # 以只读视角连接源 SQLite 数据库
    conn = sqlite3.connect(source_db_path)
    cursor = conn.cursor()

    print("⏳ 正在请求数据库排序出列...")
    # 核心前置：通过 ORDER BY entry 迫使相同词头（键名）的数据在结果集中合并连续输出
    cursor.execute("SELECT entry, paraphrase FROM mdx ORDER BY entry")

    # 初始化分组边界控制变量
    current_entry = None
    current_paras = []

    # 初始化只读探测计数器
    metrics = {'entries_processed': 0, 'subsets_found': 0}

    # 开启 CSV 审计日志流式写入通道（采用 utf-8-sig 编码兼容 Excel 中文字符显示）
    with open(log_csv_path, 'w', encoding='utf-8-sig', newline='') as f_csv:
        # 强制开启 QUOTE_ALL，为所有列数据添加封闭双引号，防止 HTML 源码内部的符号引发错列
        csv_writer = csv.writer(f_csv, quoting=csv.QUOTE_ALL)

        # 写入标准的审计字段表头
        csv_writer.writerow([
            "键名 (Entry)",
            "将被淘汰的子集_解析文字",
            "将被淘汰的子集_原HTML",
            "包容它的母体_解析文字",
            "包容它的母体_原HTML"
        ])

        def process_group(entry, paras):
            """
            内部核心函数：对归属于同一词头名下的释义进行离散集合比对。
            """
            # 通过原生 set 执行字面源码去重，滤除完全相同的 HTML 行
            unique_paras = list(set(paras))

            # 若当前词头下只有一条释义，不存在被包容的可能性，直接跳过
            if len(unique_paras) <= 1:
                return

            # 构建碎片映射表，结构为：[(原始HTML, 碎片Set, 拼接阅读文字), ...]
            fragment_mapping = []
            for html in unique_paras:
                frag_set, readable_text = parse_html_to_fragments(html)
                fragment_mapping.append((html, frag_set, readable_text))

            # 多维排序策略：
            # 1. 优先按碎片集合中的元素数量（len(x[1])）由多到少降序排序；
            # 2. 若碎片数量相同，则按原始 HTML 字符串长度（len(x[0])）由长到短降序排序。
            # 该策略确保体量最大、信息最全的释义始终处于序列首位，作为基础母体进入对比。
            fragment_mapping.sort(key=lambda x: (len(x[1]), len(x[0])), reverse=True)

            survivors = []  # 存放当前组内判定独立的幸存者元组池

            # 顺序遍历排序后的释义项
            for html, frag_set, text in fragment_mapping:
                is_subset = False
                parent_html = ""
                parent_text = ""

                # 核心数学判定：检查当前较短的离散集合 frag_set 是否是幸存者池中某个较大集合 s_frag_set 的真子集
                for s_html, s_frag_set, s_text in survivors:
                    # issubset 不关注碎片的连续性与先后顺序，只校验元素归属
                    if frag_set.issubset(s_frag_set):
                        is_subset = True
                        parent_html = s_html
                        parent_text = s_text
                        break  # 判定成立后立刻切断循环

                # 根据真子集校验结果分流处理
                if is_subset:
                    metrics['subsets_found'] += 1
                    # 全量无截断写入 CSV 报表一行
                    csv_writer.writerow([
                        entry,
                        text,
                        html,
                        parent_text,
                        parent_html
                    ])
                else:
                    # 若不能被已有集合完全包容，则判定具备独立语义，加入幸存者池作为后续判定的母体
                    survivors.append((html, frag_set, text))

        print("⏳ [2/2] 排序完成！正在全速进行集合比对，并生成审计表格...")

        # 步进遍历数据库物理游标
        for row in cursor:
            entry = str(row[0])
            para = str(row[1])

            # 初始化首行
            if current_entry is None:
                current_entry = entry

            # 若当前行词头未发生切换，持续追加进同一处理单元
            if entry == current_entry:
                current_paras.append(para)
            else:
                # 触发断点：遭遇新词头，将上一组完整条目付诸集合校验
                process_group(current_entry, current_paras)
                metrics['entries_processed'] += 1

                # 清空缓存并重置为当前新词头的首行释义
                current_entry = entry
                current_paras = [para]

                # 每解析完成 100,000 个词头，输出单行控制台日志
                if metrics['entries_processed'] % 100000 == 0:
                    print(f"   已深度分析 {metrics['entries_processed']} 个独立词头...")

        # 末尾组补漏：循环自然终止后，处理文件底部的最后一组词头
        if current_entry is not None:
            process_group(current_entry, current_paras)
            metrics['entries_processed'] += 1

    # 物理通道关闭
    conn.close()

    # ---------------- 战报输出 ----------------
    print("\n" + "=" * 40)
    print("🏆 碎片化真子集探测行动完成！(未修改任何数据库数据)")
    print("=" * 40)
    print(f"📌 扫描独立词头: {metrics['entries_processed']}")
    print(f"🎯 成功锁定“插队型/打断型”套娃垃圾: {metrics['subsets_found']} 条")
    if metrics['subsets_found'] > 0:
        print(f"📊 【全量对比侦察表】已导出至: {log_csv_path}")
        print(f"   💡 提示: 请直接用 Excel 或 WPS 打开审查，重点看带有“|”的解析文字列！")


# ================= 启动区 =================
if __name__ == "__main__":
    SOURCE_DB = "full_dict_keys_merged.db"
    LOG_CSV = "fragment_audit_report.csv"

    start_time = time.time()
    audit_fragment_subsets(SOURCE_DB, LOG_CSV)
    print(f"\n⏱️ 脚本总耗时: {round(time.time() - start_time, 2)} 秒")

'''
代码整体执行逻辑与细节说明

该脚本的主要任务是在不改动底层数据库的前提下，利用数学集合论检测隐藏在同名词头名下的插队型、打断型嵌套重复数据。该脚本通过破坏 HTML 标签边界提取文本碎块，突破了一维连续字符串比对的局限，专门审计因插入衍生短语、例句或方言标注而漏网的重复释义项。

整体流程分为四个阶段，具体逻辑拆解如下：

一、 离散碎片提取函数逻辑 (parse_html_to_fragments)
该模块是破坏物理连续性并提取核心无序元素的基础。
1. 前置拦截：通过快速检索字符串中是否存在尖括号确定其属性。若为纯文本，则将其封装为单元素 set 返回，规避无意义的解析器开销。
2. 边界物理切分：利用 BeautifulSoup 的 stripped_strings 生成器。该机制自动将 HTML 内所有被各种层级排版标签（如 <li>, <div>, <p> 等）切开的文本剥离出来，自动执行彻底的空白擦除，使得内部的各个释义片断转化为离散分布的有序字符串块列表（fragments_list）。
3. 数学集合构建：将切分出的列表转化为无序且去重的 Python set 集合结构（fragments_set），将连续的长串比对转化为无顺序关联的零散积木比对。
4. 阅读链生成：使用竖线 " | " 将 fragments_list 依次相连，显式保留被标签打断的文本切分轨迹，供生成的 CSV 报表在 Excel 中进行并排查阅。

二、 基于游标物理排序的流式分组
为了承载百万级高动态词头的内存控制，脚本在数据库读取层面铺设了线性通道。
1. 连续性拉拢：通过 SQL 执行语句 SELECT entry, paraphrase FROM mdx ORDER BY entry 确保在物理存储中离散在各处的同名词头通过排序紧挨着出列。
2. 断点状态控制：内部维持 current_entry 指针。在流式循环中，若连续行的 entry 未发生改变，释义源码将被缓存入临时列表 current_paras；一旦遭遇相异词头，说明上一处理单元物理边界已到，程序立刻触发核心处理模块 process_group 并重置边界，释放上一阶段的列表负载。

三、 降维多层级排序与真子集判定 (process_group)
该模块是执行包容判定的生杀枢纽，通过双层迭代确定数据的归属。
1. 字面预处理：通过 list(set(paras)) 优先剪除物理字节层面上完全重叠的垃圾 HTML 数据，缩小比对半径。
2. 多维降维重排：将保留下来的异构 HTML 数据通过调用 parse_html_to_fragments 升级为 (HTML, 碎片Set, 拼接文本) 三元组，并进行多维降维排序。第一关键字为“碎片数量从多到少”，第二关键字为“HTML源码字节数从长到短”。这一设计确保了当前组内体量庞大、涵盖短语最全的条目必然排在第一顺位。
3. 动态幸存者真子集计算：
   - 排序后最长、碎片最多的条目默认具备最高完备度，作为基准加入幸存者 survivors 池。
   - 序列后方的短释义（碎片较少项）依次出场挑战 survivors 池中的条目，调用底层数学判定函数 frag_set.issubset(s_frag_set)。
   - 该判定检测短集合中的每一块元素是否无条件被包含于长集合中。由于采用了数学子集逻辑，长释义中间由于作者“插队”多写入的方言标志或例句碎片（不相交部分）会浮空，不影响真子集的包含关系判定。
   - 若判定属于子集（is_subset = True），计数器自增，将当前词头、短文本字面、短 HTML、包容它的母体字面、以及母体 HTML 源码全量流式写入 CSV 表格的一行。
   - 若短文本集合中有任何一块元素在幸存者长集合中不存在（例如多义词交叉释义），判定为独立资产，加入 survivors 池，作为后续更短条目的交叉验证基准。

四、 流式 CSV 落地与资源释放
1. 强制引用包裹：CSV 流式写入器通过 quoting=csv.QUOTE_ALL 锁死所有单元格数据，将包含复杂标签与分歧符号的 HTML 全量禁锢在各自的列中，确保多级套娃审计数据结构在物理报表层面的精确呈现。
2. 物理句柄注销：在全表扫描完成且孤儿尾组被妥善处理后，退出 with 写入上下文，调用 conn.close() 正常释放源数据库的只读连接，完成探测雷达的动作闭环。
'''