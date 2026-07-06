"""
脚本名称：基于无序碎片集合真子集判定的词典重复数据物理清洗与落盘工具
输入：
    1. source_db_path (str): 输入的 SQLite 数据库路径（包含 entry 和 paraphrase 两列）。
    2. target_db_path (str): 输出的清洗后新 SQLite 数据库路径。
    3. log_csv_path (str): 记录物理删除条目对照关系的 CSV 审计日志路径。
输出：
    1. 一个全新的 SQLite 数据库：相同词头下，被判定为无序文本碎片真子集的重复释义行已被剔除，仅保留信息最全的母体行。
    2. 一个带有 UTF-8 BOM 的 CSV 文件：详细记录了因判定为子集而被淘汰的条目以及对应保留的母体条目。
主要作用：
    用于对同一词头名下的多条释义进行深度清理。利用 BeautifulSoup 将 HTML 源码切分为离散的文本碎片集合（Set），
    通过数学真子集包含关系（issubset）判定嵌套关系。与纯文本包含比对不同，该方案可以识别并清理由于中间插入其他短语
    或排版符号而导致文本不连贯的“插队型”重复数据。清洗后，幸存数据分批写入新库并重建索引。

！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！末尾有更详细的说明！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！

"""

import sqlite3
import time
import csv
from bs4 import BeautifulSoup


def parse_html_to_fragments(html_content):
    """
    核心剥离器：将 HTML 源码切分为纯文本碎片。
    html_content: 传入的单个释义源码字符串。
    返回：(fragments_set, readable_text) -> (碎片集合, 竖线拼接的文本)
    """
    # 快速前置判定：若文本不含任意尖括号，判定为非 HTML 纯文本，执行去空后直接返回单元素集合
    if '<' not in html_content and '>' not in html_content:
        clean = html_content.strip()
        return set([clean]), clean

    try:
        # 使用 lxml 解析器构建 DOM 树模型
        soup = BeautifulSoup(html_content, "lxml")
        # stripped_strings 会提取所有非空文本节点并自动去除节点首尾的不可见空白字符
        fragments_list = list(soup.stripped_strings)

        # 将列表转换为集合（Set），用于去除相同文本节点的干扰并进行后续的子集数学运算
        fragments_set = set(fragments_list)

        # 用 " | " 拼接各文本碎片，生成标准规范的文本链，用于在 CSV 审计表中展现切分细节
        readable_text = " | ".join(fragments_list)

        return fragments_set, readable_text
    except Exception:
        # 异常退避机制：若遭遇解析异常，将原始源码作为单一碎片封装返回，避免主进程中断
        return set([html_content]), html_content


def execute_fragment_subsets_cleaning(source_db_path, target_db_path, log_csv_path):
    print("⏳ [1/3] 正在连接数据库，准备执行【碎片化集合】真子集清洗与落盘...")

    # 打开源数据库连接（只读模式读取）
    conn_src = sqlite3.connect(source_db_path)
    cursor_src = conn_src.cursor()

    # 创建并初始化目标写库连接
    conn_tgt = sqlite3.connect(target_db_path)
    cursor_tgt = conn_tgt.cursor()
    # 覆盖式初始化目标表结构
    cursor_tgt.execute("DROP TABLE IF EXISTS mdx")
    cursor_tgt.execute("CREATE TABLE mdx (entry TEXT, paraphrase TEXT)")
    # 开启显式事务通道，将单行物理写入改为内存批量提交
    cursor_tgt.execute("BEGIN TRANSACTION;")

    print("⏳ 正在请求底层索引排序出列...")
    # 通过 ORDER BY entry 迫使相同词头（键名）的数据行在结果集中连续输出
    cursor_src.execute("SELECT entry, paraphrase FROM mdx ORDER BY entry")

    # 初始化分组边界控制变量
    current_entry = None
    current_paras = []

    # 用于存放待写入目标库的数据缓冲池
    insert_data = []

    # 统计指标字典
    metrics = {'entries_processed': 0, 'subsets_killed': 0}

    # 开启 CSV 物理审计日志文件的流式写入通道（采用 utf-8-sig 编码以兼容 Excel 中文字符）
    with open(log_csv_path, 'w', encoding='utf-8-sig', newline='') as f_csv:
        # 开启 csv.QUOTE_ALL 确保所有提取文本均被双引号包裹，防止 HTML 内部符号破坏表格列结构
        csv_writer = csv.writer(f_csv, quoting=csv.QUOTE_ALL)
        # 写入标准的审计字段表头
        csv_writer.writerow([
            "键名 (Entry)",
            "被淘汰的子集_解析文字",
            "被淘汰的子集_原HTML",
            "包容它的母体_解析文字",
            "包容它的母体_原HTML"
        ])

        def process_group(entry, paras):
            """
            内部核心函数：处理同一个词头下的所有释义行。
            """
            # 通过 list(set()) 执行字面源码去重，滤除内容完全相同的 HTML 源码行
            unique_paras = list(set(paras))

            # 如果去重后该词头下只有一条独立释义，直接移交待写入缓冲池，无需进行后续子集判定
            if len(unique_paras) == 1:
                insert_data.append((entry, unique_paras[0]))
                return

            # 构建碎片映射表，结构为：[(原始HTML, 碎片Set, 拼接文本), ...]
            fragment_mapping = []
            for html in unique_paras:
                frag_set, readable_text = parse_html_to_fragments(html)
                fragment_mapping.append((html, frag_set, readable_text))

            # 多维降维重排策略：
            # 1. 优先按碎片集合中的元素数量（len(x[1])）由多到少降序排序；
            # 2. 若数量一致，则按原始 HTML 源码长度（len(x[0])）由长到短降序排序。
            # 该机制保证携带信息最全、体积最大的实体数据排在首位，作为基础母体进行比对。
            fragment_mapping.sort(key=lambda x: (len(x[1]), len(x[0])), reverse=True)

            survivors = []  # 存放当前组内判定独立的幸存者数据池

            # 顺序遍历重排后的释义项
            for html, frag_set, text in fragment_mapping:
                is_subset = False
                parent_html = ""
                parent_text = ""

                # 数学子集关系判定：将当前较短集合与幸存者池中已存在的各长集合进行比对
                for s_html, s_frag_set, s_text in survivors:
                    # 调用 issubset 校验当前集合中的每一项元素是否全量包含于长集合中
                    if frag_set.issubset(s_frag_set):
                        is_subset = True
                        parent_html = s_html
                        parent_text = s_text
                        break  # 命中包含关系，确认当前项为冗余子集，终止后续比对

                # 根据判定结果分流处理
                if is_subset:
                    metrics['subsets_killed'] += 1
                    # 全量流式写入 CSV 审计日志行
                    csv_writer.writerow([
                        entry,
                        text,
                        html,
                        parent_text,
                        parent_html
                    ])
                else:
                    # 若当前项包含独有碎片，判定为独立释义，加入幸存者池作为后续条目的比对基准
                    survivors.append((html, frag_set, text))

            # 组内比对结束，将所有判定幸存下来的原始 HTML 源码连同词头送入写库缓冲池
            for s_html, _, _ in survivors:
                insert_data.append((entry, s_html))

        print("⏳ [2/3] 排序完成！正在全速执行集合比对、日志生成与分批落盘...")

        # 步进遍历数据库物理游标
        for row in cursor_src:
            entry = str(row[0])
            para = str(row[1])

            # 初始化第一行数据
            if current_entry is None:
                current_entry = entry

            # 若当前行词头与缓存词头一致，归入同一组进行累加
            if entry == current_entry:
                current_paras.append(para)
            else:
                # 触发组边界断点：调用核心函数处理上一词头组
                process_group(current_entry, current_paras)
                metrics['entries_processed'] += 1

                # 缓冲池控阀设计：若待写入缓存记录达到 50,000 条，执行批量落盘，释放物理内存
                if len(insert_data) >= 50000:
                    cursor_tgt.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)
                    insert_data = []

                # 重置边界控制变量，开启新词头的缓存
                current_entry = entry
                current_paras = [para]

                # 每处理满 100,000 个独立词头，输出单行控制台进度日志
                if metrics['entries_processed'] % 100000 == 0:
                    print(f"   已深度分析 {metrics['entries_processed']} 个独立词头...")

        # 尾部组补漏：处理全表遍历完成后，残留在缓存中的最后一组词头数据
        if current_entry is not None:
            process_group(current_entry, current_paras)
            metrics['entries_processed'] += 1

    # 尾数清理：将缓冲池中剩余的记录一次性压入目标数据库
    if insert_data:
        cursor_tgt.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)

    # 显式提交数据库事务，完成最终数据的物理同步
    cursor_tgt.execute("COMMIT;")

    print("⏳ [3/3] 正在为精简后的新数据库重建底层索引 (极速提效)...")
    # 为目标表的 entry 字段重新建立大小写不敏感（COLLATE NOCASE）的精确索引，保证检索端的调用性能
    cursor_tgt.execute("CREATE INDEX IF NOT EXISTS idx_mdx_entry ON mdx (entry COLLATE NOCASE);")

    # 关闭物理通道
    conn_src.close()
    conn_tgt.close()

    # 控制台打印最终技术战报
    print("\n" + "=" * 40)
    print("🏆 碎片化真子集斩杀与落盘行动全部完成！")
    print("=" * 40)
    print(f"📌 扫描并处理独立词头: {metrics['entries_processed']}")
    print(f"💥 成功物理斩杀“打断型”套娃垃圾: {metrics['subsets_killed']} 行")
    print(f"🗄️ 极致纯净的新数据库已成功生成！")
    if metrics['subsets_killed'] > 0:
        print(f"📊 【斩杀全量审计表】已导出至: {log_csv_path}")


# ================= 启动区 =================
if __name__ == "__main__":
    SOURCE_DB = "full_dict_keys_merged.db"
    TARGET_DB = "full_dict_fragment_cleaned.db"
    LOG_CSV = "fragment_clean_execute_report.csv"

    start_time = time.time()
    execute_fragment_subsets_cleaning(SOURCE_DB, TARGET_DB, LOG_CSV)
    print(f"\n⏱️ 脚本总耗时: {round(time.time() - start_time, 2)} 秒")

'''
代码整体执行逻辑与细节说明

该脚本的主要任务是对词典数据库进行物理清洗，剔除相同词头下由于排版增补、内容打断而产生的非连贯嵌套重复行。脚本在保留原始 HTML 源码作为最终输出的前提下，利用离散文本碎片集合进行包含关系判定，完成最终的落盘与索引重建。

整体流程分为四个阶段，具体逻辑拆解如下：

一、 离散碎片提取函数逻辑 (parse_html_to_fragments)
该模块用于破坏文本的物理顺序，提取构成网页内容的最小文本元数据块。
1. 非标签前置过滤：通过检查字符串中是否存在尖括号确定其属性。若不含标签，直接去除字符串首尾空格，并封装为单元素 Python 集合（Set）返回，规避不必要的解析资源开销。
2. 边界物理切分：利用 BeautifulSoup 的 stripped_strings 生成器，以 HTML 内部各级排版标签（如 <li>, <div>, <p> 等）作为天然物理刀刃进行文本切分。该机制会自动剔除各个独立文字块首尾的换行符与回车符，将其转换为有序的字符串列表（fragments_list）。
3. 集合化去重：将有序列表强制转换为无序的 Python 集合（fragments_set）。该动作去除了完全相同文本碎片的字面干扰，将整段网页内容的包含比对降维转换为离散数学元素的归属校验。
4. 阅读链组装：使用竖线 " | " 将有序列表中的文字顺次连接，显式保留物理断层轨迹，用于在导出的 CSV 表格中并排复核。

二、 基于游标排序的流式分组读取
为承载百万级高密度字典条目的计算，脚本在读取层面建立线性流式通道。
1. 连续性编排：SQL 执行语句使用 SELECT entry, paraphrase FROM mdx ORDER BY entry。利用物理引擎原生的词头字典序排序，使具有相同键名的多行释义在数据集中紧挨着连续出列。
2. 组边界判定：维护 current_entry 指针。在流式循环中，若连续行的 entry 未发生改变，释义源码将被追加至临时列表 current_paras；一旦遭遇新词头，判定当前处理单元物理边界已到，程序立刻触发核心处理模块 process_group 并清空缓存列表，开启下一个新词头组。

三、 多维排序与真子集包含判定 (process_group)
该模块是执行物理删除判定的核心枢纽，通过双层迭代确定数据的冗余状态。
1. 字面预去重：首先通过 list(set(paras)) 剪除物理字节层面上百分之百完全相同的原始 HTML 源码，缩小计算半径。
2. 多维降维重排：将保留下来的不同形式 HTML 源码通过调用 parse_html_to_fragments 升级为 (HTML, 碎片Set, 拼接文本) 三元组，并进行多维降维排序。第一关键字为“碎片数量从多到少”，第二关键字为“HTML源码字节数从长到短”。该机制确保了组内信息完备度最高、体积最大的条目必然排在第一顺位，优先进入幸存者池。
3. 动态幸存者真子集计算：
   - 排序后最长的条目作为基础母体，加入幸存者 survivors 池。
   - 随后出现的较短条目（碎片较少项），依次与 survivors 池中的已有长条目进行包含校验，调用底层数学判定函数 frag_set.issubset(s_frag_set)。
   - 该判定检测短集合中的每一块文本碎片是否无条件存在于长集合中。由于采用了离散集合逻辑，长释义中间由于增补而多出的独有碎片（不相交部分）会被算法跳过，不影响真子集的包含关系判定。
   - 若判定属于子集（is_subset = True），计数器自增，将当前词头、短文本字面、短 HTML、包容它的母体字面、以及母体 HTML 源码流式写入 CSV 对照表的一行。
   - 若短文本集合中有任何一项元素在幸存者长集合中不存在（例如多义词交叉释义），判定为独立资产，同样加入 survivors 池，作为后续更短条目的交叉验证基准。

四、 分批落盘、事务提交与倒排索引重建
1. 缓冲池落盘机制：组内比对结束后，将 survivors 池中保留下来的原始 HTML 源码连同词头存入临时列表 insert_data。当 insert_data 的累积长度达到 50,000 条的硬件阈值时，自动调用底层内核的 executemany 进行一次性批量物理写入并置空列表。该机制在处理百万级数据时，能防止物理内存发生线性暴涨与 OOM（内存溢出）崩溃。
2. 尾数清理与事务物理提交：循环终止后，将缓冲池中剩余的尾数记录执行写入，随后调用目标库连接对象的 commit() 方法。由于全程显式包裹在 BEGIN TRANSACTION 中，批量写入的句柄在此时一次性完成物理硬盘同步，最大化避免磁盘 I/O 带来的时间开销。
3. 重建 NOCASE 倒排索引：数据完全落盘后，通过物理引擎在目标表 mdx 的 entry 字段上建立全新的唯一方向索引，并显式附加 COLLATE  NOCASE（大小写不敏感）属性。该步骤确保了在二次封包以及后续词典软件端调用时，系统拥有最高效率的倒排索引检索机制。

'''