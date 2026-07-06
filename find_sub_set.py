"""
脚本名称：基于纯文本连续子串比对的词典去重工具
输入：
    1. source_db_path (str): 输入的 SQLite 数据库路径（包含 entry 和 paraphrase 两列）。
    2. target_db_path (str): 输出的清洗后 SQLite 数据库路径。
    3. log_csv_path (str): 记录被删除子集条目的 CSV 审计日志路径。
输出：
    1. 一个全新的 SQLite 数据库：相同词头下，被判定为连贯纯文本子集的重复释义行已被剔除。
    2. 一个带有 UTF-8 BOM 的 CSV 文件：并排记录了所有被淘汰的子集及其对应的母体数据。
主要作用：
    针对同一词头名下的多条释义，剥离其 HTML 标签并规范化为空格分隔的纯文本。
    通过一维字符串包含判定（if text in s_text），识别并清洗掉“尾部顺延追加”或“内容完全包含且连贯”的冗余释义项，
    同时将处理细节流式写入 CSV 文件，供人工审查。

        ！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！末尾有更详细的说明！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！！

"""

import sqlite3
import time
import re
import csv
from bs4 import BeautifulSoup


def extract_pure_text(html_content):
    """
    提取纯文本，消除 HTML 标签与多余空白的干扰。
    作用：将输入的包含 HTML 标记的源码，转换为连续、规范化的纯文本字符串。
    """
    # 快速前置判定：若文本不含尖括号，说明本身就是纯文本，直接去除首尾空格返回
    if '<' not in html_content and '>' not in html_content:
        return html_content.strip()
    try:
        # 使用 BeautifulSoup 和 lxml 解析器构建 DOM 树
        soup = BeautifulSoup(html_content, "lxml")
        # 提取 DOM 树中的所有文本节点，节点之间用单个空格分隔，并去除各个文本节点的首尾空白
        raw_text = soup.get_text(separator=' ', strip=True)
        # 使用正则表达式将连续的多个空白字符（换行、回车、空格等）统一替换为单个标准空格
        clean_text = re.sub(r'\s+', ' ', raw_text)
        return clean_text
    except Exception:
        # 异常退避机制：若解析发生错误，返回原始文本，防止程序崩溃
        return html_content


def remove_semantic_subsets(source_db_path, target_db_path, log_csv_path):
    print("⏳ [1/3] 正在连接数据库，准备执行全量审计的语义清洗...")

    # 打开源数据库连接（只读模式读取数据）
    conn_src = sqlite3.connect(source_db_path)
    cursor_src = conn_src.cursor()

    # 创建并初始化目标数据库
    conn_tgt = sqlite3.connect(target_db_path)
    cursor_tgt = conn_tgt.cursor()
    # 如果目标表已存在则删除，随后重新建立标准的双列 mdx 表
    cursor_tgt.execute("DROP TABLE IF EXISTS mdx")
    cursor_tgt.execute("CREATE TABLE mdx (entry TEXT, paraphrase TEXT)")
    # 开启显式事务，将单条插入改为批量提交，提升写入硬盘的性能
    cursor_tgt.execute("BEGIN TRANSACTION;")

    print("⏳ 正在请求数据库排序出列...")
    # 通过 ORDER BY entry 确保相同词头（键名）的数据在结果集中连续出现
    cursor_src.execute("SELECT entry, paraphrase FROM mdx ORDER BY entry")

    # 初始化分组变量，用于处理连续相同词头的数据块
    current_entry = None
    current_paras = []
    insert_data = []  # 写库缓冲池

    # 统计指标字典
    metrics = {
        'entries_processed': 0,
        'subsets_killed': 0
    }

    # 开启 CSV 审计日志文件的流式写入
    # 使用 utf-8-sig 编码自动添加 BOM 头，确保 Microsoft Excel 打开中文时不出现乱码
    with open(log_csv_path, 'w', encoding='utf-8-sig', newline='') as f_csv:
        # 开启 csv.QUOTE_ALL，强制为所有单元格数据加上双引号，防止 HTML 源码内部的逗号与换行破坏表格结构
        csv_writer = csv.writer(f_csv, quoting=csv.QUOTE_ALL)

        # 写入审计表格的表头
        csv_writer.writerow([
            "键名 (Entry)",
            "被淘汰的纯文本内容 (子集)",
            "被淘汰的完整HTML源码",
            "包容它的母体纯文本内容",
            "包容它的母体完整HTML源码"
        ])

        def process_group(entry, paras):
            """
            内部核心函数：处理同一个词头下的所有释义行。
            """
            # 首先利用 list(set()) 进行字面源码层面的物理去重
            unique_paras = list(set(paras))

            # 如果去重后该词头下只有一条释义，无需进行子集比对，直接送入写库缓冲池
            if len(unique_paras) == 1:
                insert_data.append((entry, unique_paras[0]))
                return

            # 构建文本映射列表，元素格式为：(原始HTML源码, 提取后的规范化纯文本)
            text_mapping = []
            for html in unique_paras:
                text_mapping.append((html, extract_pure_text(html)))

            # 核心排序逻辑：按照规范化后的纯文本长度从大到小进行降序排序
            # 长度最长的词条排在前面，作为潜在的母体优先进入比对池
            text_mapping.sort(key=lambda x: len(x[1]), reverse=True)

            survivors = []  # 存放当前词头下判定存活的 (HTML, 纯文本) 元组

            # 开始遍历排序后的释义项
            for html, text in text_mapping:
                is_subset = False
                parent_html = ""
                parent_text = ""

                # 一维线性字符串包含判定：检查当前较短的纯文本，是否完整、连续地存在于已存活的较长纯文本中
                for s_html, s_text in survivors:
                    if text in s_text:
                        is_subset = True
                        parent_html = s_html
                        parent_text = s_text
                        break  # 一旦被判定为某一条目的子集，立刻终止后续查找

                # 根据判定结果分流处理
                if is_subset:
                    metrics['subsets_killed'] += 1
                    # 全量流式写入 CSV 文件，不做任何字符截断
                    csv_writer.writerow([
                        entry,
                        text,
                        html,
                        parent_text,
                        parent_html
                    ])
                else:
                    # 若不属于任何已有长条目的子集，则判定为独立释义，加入存活池
                    survivors.append((html, text))

            # 遍历结束后，将所有在比对中存活下来的原始 HTML 数据送入写库缓冲池
            for s_html, _ in survivors:
                insert_data.append((entry, s_html))

        print("⏳ [2/3] 排序完成！正在执行语义清洗，并实时生成 Excel 审计报告...")

        # 遍历源数据库的排序游标
        for row in cursor_src:
            entry = row[0]
            para = row[1]

            # 初始化第一条记录
            if current_entry is None:
                current_entry = entry

            # 若读取到的当前行词头与当前缓存词头一致，归入同一组进行累加
            if entry == current_entry:
                current_paras.append(para)
            else:
                # 遇到新的词头，说明当前组结束，触发核心函数处理当前组
                process_group(current_entry, current_paras)
                metrics['entries_processed'] += 1

                # 缓冲池控阀：待写入数据达到 50,000 条时，执行一次批量落盘，防止占用过多内存
                if len(insert_data) >= 50000:
                    cursor_tgt.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)
                    insert_data = []

                # 重置分组变量，开启下一个新词头的统计
                current_entry = entry
                current_paras = [para]

                # 进度每达到 100,000 个独立词头，在控制台打印一次计数
                if metrics['entries_processed'] % 100000 == 0:
                    print(f"   已深度解析 {metrics['entries_processed']} 个独立词头...")

        # 孤儿组补漏：处理全库最后剩下的一组词头数据
        if current_entry is not None:
            process_group(current_entry, current_paras)
            metrics['entries_processed'] += 1

    # 尾数清理：将缓冲池中最后剩余不足 50,000 条的数据全部压入目标数据库
    if insert_data:
        cursor_tgt.executemany("INSERT INTO mdx VALUES (?, ?)", insert_data)

    # 提交最终的数据库事务，完成物理落盘
    conn_tgt.commit()

    print("⏳ [3/3] 正在为精简后的新数据库重建索引...")
    # 重建具有 COLLATE NOCASE 属性的精确索引，以适配词典软件不区分大小写的检索需求
    cursor_tgt.execute("CREATE INDEX IF NOT EXISTS idx_mdx_entry ON mdx (entry COLLATE NOCASE);")

    # 关闭数据库通道
    conn_src.close()
    conn_tgt.close()

    # 控制台打印最终核查战报
    print("\n" + "=" * 40)
    print("🏆 语义级斩杀与全量审计完成！")
    print("=" * 40)
    print(f"📌 处理独立根键: {metrics['entries_processed']}")
    print(f"💥 成功斩杀语义套娃: {metrics['subsets_killed']} 行")
    if metrics['subsets_killed'] > 0:
        print(f"📊 极度详细的【全量对比审计表】已导出至: {log_csv_path}")
        print(f"   💡 提示: 请直接用 Excel 或 WPS 双击打开该文件进行审查！")


# ================= 启动区 =================
if __name__ == "__main__":
    SOURCE_DB = "full_dict_slash_removed_1.db"
    TARGET_DB = "full_dict_semantic_cleaned_2(remove_slash_then_remove_subset).db"
    LOG_CSV = "2nd_remove_subset.csv"

    start_time = time.time()
    remove_semantic_subsets(SOURCE_DB, TARGET_DB, LOG_CSV)
    print(f"\n⏱️ 脚本总耗时: {round(time.time() - start_time, 2)} 秒")


'''
代码整体执行逻辑与细节说明

该脚本的主要任务是解决词典中由于多次数据合并或追加产生的线性重复条目问题。通过剥离 HTML 标签、规范化连续空白，在确保词头对应的释义文本在物理字面上满足一维线性包含的前提下，实现条目的合并去重。

整体流程分为四个阶段，具体逻辑拆解如下：

一、 规范化纯文本提取函数逻辑 (extract_pure_text)
该模块是后续文本长度排序与包含引用的基础基准。
1. 前置过滤：通过检测字符串中是否包含尖括号（'<' 和 '>'）来快速分流。若不包含，直接跳过 DOM 解析器，执行首尾去空格后返回。
2. 标签剥离：利用 BeautifulSoup 的 get_text 函数，设置 separator=' ' 参数，确保 HTML 标签被移除时，原本隔开的文本节点之间会用一个标准空格进行物理填充，防止单词发生粘连。
3. 空白规范化：针对 BeautifulSoup 提取出的纯文本，利用正则表达式 re.sub(r'\s+', ' ', raw_text) 将所有换行符、回车符、连续空格等彻底压缩为单空格，使所有条目的文本数据处于一维连续字符串的相同比对维度。

二、 数据线性流式读入与分组
为了在内存有限的机器上处理数百万行级的数据，脚本采用了流式读入加游标排序的分组机制。
1. 排序读取：SQL 执行语句使用 SELECT entry, paraphrase FROM mdx ORDER BY entry。通过数据库原生的 entry 字段排序，使得具有相同词头的多条释义行在读取序列中挨个出列。
2. 边界判定：维护 current_entry 变量。遍历过程中，若新读取行的词头与缓存一致，则将释义推入 current_paras 列表中；若词头发生变化，则判定当前组结束，立刻将缓存列表交付内部核心处理函数 process_group，并在完成后清空缓存，开启下一个词头组。

三、 降维排序与子串包含判定 (process_group)
此模块为本脚本的生杀判定核心，执行对同名词头下多行释义的去重过滤。
1. 源码去重：首先通过 list(set(paras)) 滤除由于数据重叠导致的、在物理字节上百分之百完全相同的 HTML 源码行。
2. 降维排序：将去重后的每条 HTML 源码调用 extract_pure_text 转换为一维纯文本，并组合成 (HTML, 纯文本) 元组，随后执行以纯文本长度为基准的降维排序（reverse=True）。长度最长（携带信息可能最全）的条目排在首位。
3. 动态幸存者迭代比对：
   - 排序后最长的条目直接进入 survivors 幸存者池作为基准。
   - 随后出场的较短文本条目，依次与 survivors 池中已存在的较长条目进行一维连续子串比对（if text in s_text）。
   - 若短文本被完全且连续地包含在某一个长文本中，is_subset 标记转为 True。程序累加 subsets_killed 指标，并将该词头、短文本字面、短 HTML、包容它的长文本字面及长 HTML 完整写入 CSV 审计行。
   - 若短文本未能被幸存者池中的任何条目完全包含（例如属于同义词的交叉释义），则该条目被判定为独立释义，同样加入 survivors 池，作为后续更短条目的比对基准。
4. 缓冲池物理落盘：处理完毕后，将 survivors 池中保留下来的原始 HTML 源码配对词头装入 insert_data。当 insert_data 累积达 50,000 条记录时，执行一次批量插入（executemany）并清空缓冲池，平衡物理内存。

四、 事务提交与倒排索引重建
1. 事务物理落盘：遍历结束后，调用目标库连接对象的 commit() 方法。由于全程显式包裹在 BEGIN TRANSACTION 中，批量写入的句柄在此时一次性完成物理硬盘同步，最大化避免磁盘 I/O 带来的时间开销。
2. 重建 NOCASE 倒排索引：数据物理写入完成后，针对目标表 mdx 的 entry 字段建立基于大小写不敏感（COLLATE NOCASE）的高速倒排索引。该步骤保障了后续将数据库直接打包成 MDX 词典文件时，词典检索端具有毫秒级的精确与模糊查询响应速度。

'''