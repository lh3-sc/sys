import os
import uuid
import cv2
import torch
from PIL import Image
from transformers import Qwen2_5_VLForConditionalGeneration, AutoProcessor

# 文档标题提取（PDF/Word）
try:
    from services.fs_service import extract_pdf_title, extract_word_title
except Exception:
    extract_pdf_title = None
    extract_word_title = None
try:
    from moviepy import VideoFileClip
except ImportError:
    from moviepy.editor import VideoFileClip

# 尝试导入sentence-transformers用于语义检索
try:
    from sentence_transformers import SentenceTransformer
    import numpy as np
except ImportError:
    SentenceTransformer = None
    np = None

# 全局模型实例
_qwen_model = None
_qwen_processor = None
_embedding_model = None

def get_qwen_model():
    """获取Qwen2.5-VL模型（单例模式）"""
    global _qwen_model, _qwen_processor
    
    if _qwen_model is None:
        print("正在加载 Qwen2.5-VL-3B-Instruct 模型...")
        
        # 优先使用本地models目录，其次使用环境变量，最后使用HF缓存
        script_dir = os.path.dirname(os.path.dirname(__file__))
        local_model_dir = os.path.join(script_dir, "models", "Qwen2.5-VL-3B-Instruct")
        
        if os.path.isdir(local_model_dir) and os.path.exists(os.path.join(local_model_dir, "config.json")):
            model_id = local_model_dir
            print(f"使用本地模型: {model_id}")
        else:
            model_id = os.environ.get('QWEN_VL_MODEL_PATH', 'Qwen/Qwen2.5-VL-3B-Instruct')
            if model_id == 'Qwen/Qwen2.5-VL-3B-Instruct':
                print(f"使用HF模型ID（将从缓存加载）: {model_id}")
                print(f"提示: 运行 python models/download_qwen_model.py 可下载到本地")
            else:
                print(f"使用环境变量指定的模型: {model_id}")
        
        # 加载处理器
        _qwen_processor = AutoProcessor.from_pretrained(
            model_id,
            trust_remote_code=True
        )
        
        # 使用 float16 + FlashAttention，自动设备映射（减少显存压力，避免强制全量上显存）
        print("使用 float16 + FlashAttention 加载模型（auto 设备映射）...")
        _qwen_model = Qwen2_5_VLForConditionalGeneration.from_pretrained(
            model_id,
            torch_dtype=torch.float16,
            attn_implementation="flash_attention_2",
            device_map="auto",  # 允许自动切分，减少显存爆掉风险
            low_cpu_mem_usage=True,
            trust_remote_code=True
        )
        print("Qwen2.5-VL-3B-Instruct 模型加载完成（float16 + FlashAttention，auto设备映射）。")
    
    return _qwen_processor, _qwen_model


def get_embedding_model():
    """获取中文语义嵌入模型（单例模式）- 用于目录推荐"""
    global _embedding_model
    
    if SentenceTransformer is None:
        print("[语义模型] sentence-transformers 未安装")
        return None
    
    if _embedding_model is None:
        try:
            print("[语义模型] 正在加载 bge-small-zh-v1.5 模型...")
            
            # 优先使用本地模型目录
            script_dir = os.path.dirname(os.path.dirname(__file__))
            local_model_dir = os.path.join(script_dir, "models", "bge-small-zh-v1.5")
            
            if os.path.isdir(local_model_dir):
                model_id = local_model_dir
                print(f"[语义模型] 使用本地模型: {model_id}")
            else:
                model_id = "BAAI/bge-small-zh-v1.5"
                print(f"[语义模型] 使用HuggingFace模型: {model_id}")
            
            _embedding_model = SentenceTransformer(model_id)
            print("[语义模型] bge-small-zh-v1.5 加载完成")
        except Exception as e:
            print(f"[语义模型] 加载失败: {e}")
            return None
    
    return _embedding_model


def semantic_folder_match(content: str, folder_paths: list, top_k: int = 10) -> list:
    """
    语义匹配目录 - 使用 bge-small-zh-v1.5 计算语义相似度
    
    Args:
        content: 文件名/描述/提取的内容
        folder_paths: 目录路径列表 [{'path': 'xx/yy', 'displayName': 'xx > yy', 'full_path': '...'}]
        top_k: 返回前k个最相似的目录
    
    Returns:
        排序后的目录列表，包含 score 字段
    """
    model = get_embedding_model()
    
    if model is None or np is None:
        print("[语义匹配] 模型未加载，回退到关键词匹配")
        return None
    
    if not content or not folder_paths:
        return []
    
    # bge 模型相似度校正偏移量（bge 输出偏高，减去此值使阈值更合理）
    BGE_SCORE_OFFSET = 0.3
    
    try:
        # 准备目录文本（使用 displayName，如 "青东煤矿 > 电机车 > 2号架线式电机车"）
        folder_texts = [f['displayName'].replace(' > ', ' ') for f in folder_paths]
        
        # 编码内容和目录
        content_embedding = model.encode(content, normalize_embeddings=True)
        folder_embeddings = model.encode(folder_texts, normalize_embeddings=True)
        
        # 计算余弦相似度（由于已归一化，直接点积）
        similarities = np.dot(folder_embeddings, content_embedding)
        
        # 构建结果（应用偏移校正，但不低于0）
        results = []
        for i, folder in enumerate(folder_paths):
            adjusted_score = max(0, float(similarities[i]) - BGE_SCORE_OFFSET)
            results.append({
                'path': folder['path'],
                'full_path': folder['full_path'],
                'displayName': folder['displayName'],
                'score': round(adjusted_score, 3)
            })
        
        # 按相似度排序
        results.sort(key=lambda x: x['score'], reverse=True)
        
        return results[:top_k] if top_k else results
    
    except Exception as e:
        print(f"[语义匹配] 计算失败: {e}")
        return None


def generate_image_description(image_path):
    """为图片生成描述"""
    try:
        processor, model = get_qwen_model()
        
        # 打开图片
        image = Image.open(image_path).convert("RGB")
        
        # 创建符合Qwen2.5-VL格式的对话消息 - 返回完整描述
        messages = [
            {"role": "system", "content": "你是矿井公司的文档管理助手。"},
            {"role": "user", "content": [
                {"type": "image", "image": image_path},
                {"type": "text", "text": "请用中文详细描述这张图片的内容，重点关注图片中的文字信息和场景。如果图片中包含设备名称、检验日期、文档标题、矿井名称等关键信息，请在描述中明确提及。"}
            ]}
        ]
        
        # 应用聊天模板
        prompt = processor.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True
        )
        
        # 处理输入
        inputs = processor(
            text=prompt,
            images=image,
            return_tensors="pt",
            padding=True
        ).to(model.device)
        
        # 生成描述
        with torch.no_grad():
            generated_ids = model.generate(
                **inputs,
                max_new_tokens=500,
                do_sample=False,
                temperature=0.1,
                top_p=0.9
            )
        
        # 只获取新生成的部分
        generated_ids_trimmed = generated_ids[:, inputs.input_ids.shape[1]:]
        
        # 解码生成的文本
        output_text = processor.batch_decode(
            generated_ids_trimmed,
            skip_special_tokens=True,
            clean_up_tokenization_spaces=False
        )[0]
        
        # 清理输出
        caption = output_text.strip()
        
        if not caption:
            caption = "系统未能为这张图生成详细描述。"
        
        return caption
    
    except Exception as e:
        print(f"图片描述生成失败: {str(e)}")
        return f"图片描述生成失败: {str(e)}"


def extract_document_title(file_path: str, ext: str, original_name: str = None) -> str:
    """提取文档标题/摘要，只返回原始标题，不做结构化信息拼装。
    
    Args:
        file_path: 文件路径（可能是临时文件）
        ext: 文件扩展名
        original_name: 原始文件名（如果是临时文件，应提供原始文件名）
    """
    import re
    
    ext = (ext or '').lower()
    # 仅提取标题文本，不做结构化字段提取
    
    # PDF/Word 使用已有提取函数，提取前100字进行分析
    raw_text = None
    if ext == 'pdf' and extract_pdf_title:
        try:
            with open(file_path, 'rb') as fp:
                title = extract_pdf_title(fp, max_chars=100)
                if title:
                    raw_text = title.strip()
        except Exception:
            pass
    if ext in {'doc', 'docx'} and extract_word_title:
        try:
            with open(file_path, 'rb') as fp:
                title = extract_word_title(fp, max_chars=100)
                if title:
                    raw_text = title.strip()
        except Exception:
            pass
    
    # Excel 提取标题（优先取第一个有意义的单元格内容）
    if ext in {'xls', 'xlsx'}:
        print(f'[Excel提取] 开始提取: {file_path}, 扩展名: {ext}')
        
        def find_title_cell(cells_iterator):
            """从单元格中找到第一个像标题的内容"""
            for cell_value in cells_iterator:
                if cell_value:
                    val = str(cell_value).strip()
                    # 过滤掉太短的、纯数字的、或看起来像表头字段的
                    if len(val) >= 4 and not val.isdigit():
                        return val[:100]
            return None
        
        # 先尝试用 openpyxl
        try:
            from openpyxl import load_workbook
            print(f'[Excel提取] 尝试用openpyxl打开文件')
            wb = load_workbook(file_path, read_only=True, data_only=True)
            ws = wb.active
            print(f'[Excel提取] openpyxl加载成功, max_row={ws.max_row}, max_column={ws.max_column}')
            
            # 逐行扫描，找第一个有意义的单元格
            for row in range(1, min(10, (ws.max_row or 0) + 1)):
                for col in range(1, min(10, (ws.max_column or 0) + 1)):
                    cell_value = ws.cell(row, col).value
                    if cell_value:
                        val = str(cell_value).strip()
                        if len(val) >= 4 and not val.isdigit():
                            raw_text = val[:100]
                            wb.close()
                            print(f'[Excel提取] openpyxl找到标题: {raw_text[:50]}')
                            break
                if raw_text:
                    break
            if not raw_text:
                wb.close()
        except Exception as e:
            print(f'[Excel提取] openpyxl失败: {e}')
        
        # 再尝试用 xlrd
        if not raw_text:
            try:
                import xlrd
                print(f'[Excel提取] 尝试用xlrd打开xls文件')
                wb = xlrd.open_workbook(file_path, formatting_info=False)
                
                for sheet_idx in range(wb.nsheets):
                    ws = wb.sheet_by_index(sheet_idx)
                    print(f'[Excel提取] xlrd工作表[{sheet_idx}]: {ws.name}, nrows={ws.nrows}, ncols={ws.ncols}')
                    
                    if ws.nrows > 0 and ws.ncols > 0:
                        for row in range(min(10, ws.nrows)):
                            for col in range(min(10, ws.ncols)):
                                cell_value = ws.cell_value(row, col)
                                if cell_value:
                                    val = str(cell_value).strip()
                                    if len(val) >= 4 and not val.isdigit():
                                        raw_text = val[:100]
                                        print(f'[Excel提取] xlrd找到标题: {raw_text[:50]}')
                                        break
                            if raw_text:
                                break
                    if raw_text:
                        break
            except Exception as e:
                print(f'[Excel提取] xlrd失败: {e}')
        
        # 最后尝试用 pandas
        if not raw_text:
            try:
                import pandas as pd
                print(f'[Excel提取] 尝试用pandas打开文件')
                df = pd.read_excel(file_path, header=None, nrows=10)
                print(f'[Excel提取] pandas加载成功, shape={df.shape}')
                
                for row in range(min(10, len(df))):
                    for col in range(min(10, len(df.columns))):
                        cell_value = df.iloc[row, col]
                        if pd.notna(cell_value):
                            val = str(cell_value).strip()
                            if len(val) >= 4 and not val.isdigit():
                                raw_text = val[:100]
                                print(f'[Excel提取] pandas找到标题: {raw_text[:50]}')
                                break
                    if raw_text:
                        break
            except Exception as e:
                print(f'[Excel提取] pandas失败: {e}')
    
    # TXT 提取前几行
    if ext == 'txt' and not raw_text:
        try:
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                lines = []
                for i, line in enumerate(f):
                    if i >= 3:
                        break
                    line = line.strip()
                    if line:
                        lines.append(line)
                if lines:
                    raw_text = ' '.join(lines)[:100]
        except Exception as e:
            print(f'[TXT提取] 提取失败: {e}')
    
    # 如果提取到原始文本，直接返回（不做结构化提取）
    if raw_text:
        print(f'[文档提取] 返回标题: {raw_text[:50]}')
        return raw_text
    
    # 兜底：使用文件名
    if original_name:
        base_name = original_name
    else:
        base_name = os.path.basename(file_path)
    name_without_ext = os.path.splitext(base_name)[0]
    return name_without_ext[:50]


def generate_document_description(file_path: str, original_name: str = None) -> str:
    """为文档生成简要描述（优先提取标题）。
    
    Args:
        file_path: 文件路径（可能是临时文件）
        original_name: 原始文件名（如果是临时文件，应提供原始文件名）
    """
    ext = os.path.splitext(file_path)[1].lower().lstrip('.')
    title = extract_document_title(file_path, ext, original_name) if extract_document_title else ''
    if title:
        return f"文档标题：{title}"
    # 兜底用文件名
    base_name = os.path.basename(file_path)
    return f"文档：{base_name}"


def extract_key_frames(video_path, num_frames=4):
    """从视频中提取关键帧（均匀分布）"""
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError(f"无法打开视频文件: {video_path}")
    
    # 获取视频信息
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    frames = []
    
    # 均匀分布提取关键帧
    frame_indices = [int(i * total_frames / num_frames) for i in range(num_frames)]
    
    for idx in frame_indices:
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ret, frame = cap.read()
        if ret:
            # 转换为RGB格式
            frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            pil_image = Image.fromarray(frame_rgb)
            frames.append(pil_image)
    
    cap.release()
    print(f"成功提取 {len(frames)}/{num_frames} 帧")
    return frames


def generate_video_description(video_path):
    """为视频生成描述（使用关键帧）"""
    try:
        # 提取关键帧
        frames = extract_key_frames(video_path, num_frames=4)
        if not frames:
            return "视频处理失败：无法提取有效帧"
        
        # 加载模型
        processor, model = get_qwen_model()
        
        # 构造提示词 - 返回完整描述
        prompt = (
            "请分析以下视频帧，生成详细的内容描述。"
            "需要包括：场景环境、重要的文字信息、主要设备、可能的用途。"
            "如果是煤矿相关视频，重点描述设备、操作流程或安全细节。"
            "如果视频中包含设备名称、检验日期、矿井名称等关键信息，请在描述中明确提及。"
        )
        
        # 构建模型输入
        messages = [
            {"role": "system", "content": "你是矿井公司的文档管理助手。"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    *[{"type": "image", "image": frame} for frame in frames]
                ]
            }
        ]
        
        # 预处理输入
        text_prompt = processor.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True
        )
        
        inputs = processor(
            text=text_prompt,
            images=frames,
            return_tensors="pt",
            padding=True,
            truncation=True
        ).to(model.device)
        
        # 生成描述
        with torch.no_grad():
            outputs = model.generate(
                **inputs,
                max_new_tokens=500,
                do_sample=True,
                temperature=0.7,
                top_p=0.9
            )
        
        # 解码结果
        response = processor.decode(
            outputs[0][len(inputs["input_ids"][0]):],
            skip_special_tokens=True
        )
        
        return response.strip() or "视频内容描述生成失败"
    
    except Exception as e:
        print(f"视频描述生成失败: {str(e)}")
        return f"视频描述生成失败: {str(e)}"


def extract_audio_from_video(video_path, output_audio_path):
    """从视频文件中提取音频"""
    print(f"正在从视频提取音频...")
    try:
        with VideoFileClip(video_path) as video:
            audio = video.audio
            if audio:
                audio.write_audiofile(output_audio_path, logger=None)
                print("音频提取成功")
                return True
            else:
                print("视频中没有音频轨道")
                return False
    except Exception as e:
        print(f"音频提取失败: {str(e)}")
        return False


def generate_audio_description(audio_path):
    """为音频生成描述（优先使用Whisper，回退到FunASR）"""
    try:
        try:
            from funasr import AutoModel
        except ImportError:
            return "语音识别功能需要安装 whisper 或 funasr 库"
        
        print("正在加载 FunASR 模型...")
        model = AutoModel(
            model="damo/speech_paraformer-large-vad-punc_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
            vad_model="fsmn-vad",
            punc_model="ct-punc",
        )
        print("FunASR 模型加载完成，正在识别...")
        
        result = model.generate(
            input=audio_path,
            batch_size_token=5000,
            hotword="专业术语 5.0"
        )
        
        if result and len(result) > 0:
            text = result[0].get("text", "")
            if text:
                print("FunASR 语音识别成功")
                return f"音频内容：{text}"
            else:
                return "未识别到音频内容"
        else:
            return "语音识别失败"
    
    except Exception as e:
        print(f"音频描述生成失败: {str(e)}")
        return f"音频描述生成失败: {str(e)}"


def generate_batch_description(file_paths, file_type):
    """为批量文件生成统一描述（基于前2个文件）"""
    try:
        descriptions = []
        
        for i, file_path in enumerate(file_paths[:2], 1):
            print(f"正在处理第 {i}/{len(file_paths)} 个文件...")
            
            if file_type == 'image':
                desc = generate_image_description(file_path)
            elif file_type == 'video':
                desc = generate_video_description(file_path)
            elif file_type == 'audio':
                desc = generate_audio_description(file_path)
            elif file_type == 'document':
                desc = generate_document_description(file_path)
            else:
                continue
            
            descriptions.append(f"文件{i}：{desc}")
        
        if not descriptions:
            return "批量处理失败：无法生成描述"
        
        # 合并描述
        if len(descriptions) == 1:
            return descriptions[0]
        else:
            # 使用分号分隔多个文件的描述
            combined = "；".join(descriptions)
            return f"批量文件描述：{combined}"
    
    except Exception as e:
        print(f"批量描述生成失败: {str(e)}")
        return f"批量描述生成失败: {str(e)}"
