import win32com.client as win32
import os
import pythoncom  # 解决多线程/多次调用时的 COM 初始化问题

def wps_pdf_to_word_auto(pdf_path, word_path):
    """
    全自动调用 WPS 本地 COM API 转换扫描件 PDF 为 Word（无手动点击、无界面弹出）
    :param pdf_path: 本地扫描件 PDF 绝对路径（如 r"D:\扫描件.pdf"）
    :param word_path: 输出 Word 绝对路径（如 r"D:\转换后.docx"）
    :return: 转换成功返回 True，失败返回 False
    """
    # 初始化 COM 环境（解决多次调用报错问题）
    pythoncom.CoInitialize()
    
    wps_app = None
    pdf_doc = None
    try:
        # 1. 启动 WPS PDF 专属 COM 对象（核心修正：改用 WPS.Application 而非 KWps.Application）
        # WPS.Application 是 WPS 主程序接口，兼容 PDF 处理
        wps_app = win32.Dispatch("WPS.Application")
        # 强制后台运行，无任何界面/弹窗
        wps_app.Visible = False
        wps_app.DisplayAlerts = 0  # 关闭所有提示框（包括 OCR 确认、格式兼容弹窗）
        wps_app.ScreenUpdating = False  # 禁用屏幕刷新，进一步确保无界面
        
        # 2. 校验输入文件合法性（避免因文件不存在/权限问题报错）
        if not os.path.exists(pdf_path):
            print(f"错误：PDF 文件不存在 → {pdf_path}")
            return False
        if not pdf_path.lower().endswith(".pdf"):
            print(f"错误：不是 PDF 文件 → {pdf_path}")
            return False
        
        # 3. 打开扫描件 PDF（WPS 会自动识别为图像型 PDF）
        # 关键参数：ConfirmConversions=False 禁用转换确认弹窗
        pdf_doc = wps_app.Documents.Open(
            FileName=pdf_path,
            ConfirmConversions=False,  # 核心：禁用“是否转换格式”弹窗
            ReadOnly=False
        )
        
        # 4. 强制启用 OCR 并保存为 Word（针对扫描件的核心操作）
        # FileFormat=16 对应 .docx 格式，1 对应 .doc 格式
        # 扫描件会自动触发 WPS 云端 OCR（需联网，会员自动解锁无限制）
        pdf_doc.SaveAs(
            FileName=word_path,
            FileFormat=16,  # 16 = WdSaveFormat.wdFormatXMLDocument (.docx)
            EnableOCR=True,  # 显式启用 OCR（关键：无需手动点击确认 OCR）
            ReadOnlyRecommended=False,
            CreateBackup=False
        )
        
        print(f"✅ 转换成功！Word 文件已保存至：\n{word_path}")
        return True

    except Exception as e:
        print(f"❌ 转换失败：{str(e)}")
        # 常见报错原因：
        # 1. WPS 未安装/版本过低（需 WPS 2021 及以上）；
        # 2. PDF 加密/损坏（需先解密）；
        # 3. 无 WPS 会员（免费版 OCR 有页数限制，会静默失败）；
        # 4. 路径含中文/特殊字符（需用绝对路径+原始字符串 r""）；
        return False

    finally:
        # 5. 强制释放资源（即使报错也关闭文档和 WPS，避免残留进程）
        if pdf_doc is not None:
            try:
                pdf_doc.Close(SaveChanges=False)  # 不保存 PDF 改动
            except:
                pass
        if wps_app is not None:
            try:
                wps_app.Quit()  # 退出 WPS 主程序
            except:
                pass
        # 释放 COM 环境
        pythoncom.CoUninitialize()

# 调用示例（直接运行即可，无任何手动操作）
if __name__ == "__main__":
    # 注意：路径必须用 绝对路径 + 原始字符串（r""），避免中文/转义符问题
    LOCAL_PDF = r"C:\Users\longs\Desktop\国家能源局_20211207_关于印发《智能化示范煤矿验收管理办法（试行）》的通知.pdf"    # 你的扫描件 PDF 绝对路径
    LOCAL_WORD = r"C:\Users\longs\Desktop\转换后.docx" # 输出 Word 绝对路径
    
    # 一键全自动转换
    wps_pdf_to_word_auto(LOCAL_PDF, LOCAL_WORD)