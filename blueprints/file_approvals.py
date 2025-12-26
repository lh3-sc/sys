"""
文件审批信息相关API
"""
import os
from flask import Blueprint, request, jsonify, send_file
from sys.config import SIGNATURE_DIR, TMP_UPLOAD_FOLDER
from sys.security import login_required
from sys.services.fs_service import sanitize_name
from sys.db import query

bp_file_approvals = Blueprint('file_approvals', __name__, url_prefix='/api/file-approvals')


@bp_file_approvals.get('/info')
@login_required
def get_file_approval_info():
    """获取文件的审批信息（包括审批人和签名）"""
    file_path = request.args.get('path', '').strip()
    if not file_path:
        return jsonify({'success': False, 'error': '缺少文件路径'}), 400
    
    try:
        # 从完整文件路径中提取文件夹路径和文件名
        # file_path 格式: D:\HX\Multidata_files\check\青东煤矿\...\正文001.jpg
        # target_path 格式: D:\HX\Multidata_files\check\青东煤矿\...\ (文件夹路径)
        # file_name: 正文001.jpg
        
        # 标准化路径分隔符
        normalized_path = file_path.replace('/', '\\')
        
        # 分离文件夹路径和文件名
        if '\\' in normalized_path:
            folder_path = normalized_path.rsplit('\\', 1)[0]
            file_name = normalized_path.rsplit('\\', 1)[1]
        else:
            folder_path = ''
            file_name = normalized_path
        
        # 查询该文件的审批记录（状态为approved）
        # 匹配 target_path（文件夹路径）和 file_name（文件名）
        rows = query('''
            SELECT fa.id, fa.file_name, fa.status,
                   fa.check_admin_name, fa.check_admin_approved_at, fa.check_admin_comment,
                   fa.target_mine_admin_id, fa.target_mine_admin_name,
                   fa.final_approver_name, fa.final_approved_at, fa.final_approver_comment,
                   u1.signature as check_admin_signature,
                   u2.signature as mine_admin_signature,
                   fa.target_path
            FROM file_approvals fa
            LEFT JOIN users u1 ON fa.check_admin_name = u1.username
            LEFT JOIN users u2 ON fa.final_approver_name = u2.username
            WHERE fa.target_path = %s AND fa.file_name = %s AND fa.status = 'approved'
            ORDER BY fa.final_approved_at DESC
            LIMIT 1
        ''', (folder_path, file_name))
        
        if not rows:
            return jsonify({'success': True, 'has_approval': False})
        
        row = rows[0]
        approval_info = {
            'has_approval': True,
            'file_name': row[1],
            'status': row[2],
            'target_path': row[13],
            'approvers': []
        }
        
        # 第一阶段审批人（检查管理员）
        if row[3]:  # check_admin_name
            approver1 = {
                'name': row[3],
                'role': '检查管理员',
                'approved_at': str(row[4]) if row[4] else None,
                'comment': row[5] if row[5] else '',
                'signature_url': f'/api/profile/signature/{row[11]}' if row[11] else None
            }
            approval_info['approvers'].append(approver1)
        
        # 第二阶段审批人（矿区管理员）- 仅当 target_mine_admin_id 不为空时才添加
        if row[6] and row[8]:  # target_mine_admin_id 和 final_approver_name 都存在
            approver2 = {
                'name': row[8],
                'role': '矿区管理员',
                'approved_at': str(row[9]) if row[9] else None,
                'comment': row[10] if row[10] else '',
                'signature_url': f'/api/profile/signature/{row[12]}' if row[12] else None
            }
            approval_info['approvers'].append(approver2)
        
        return jsonify({'success': True, **approval_info})
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500


@bp_file_approvals.get('/export-pdf')
@login_required
def export_approval_pdf():
    """导出审批信息为PDF"""
    file_path = request.args.get('path', '').strip()
    if not file_path:
        return jsonify({'success': False, 'error': '缺少文件路径'}), 400
    
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import inch, cm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, PageBreak
        from reportlab.lib import colors
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.lib.enums import TA_LEFT, TA_CENTER
        from datetime import datetime
        
        # 注册中文字体（使用系统字体）
        try:
            pdfmetrics.registerFont(TTFont('SimSun', 'C:/Windows/Fonts/simsun.ttc'))
            pdfmetrics.registerFont(TTFont('SimHei', 'C:/Windows/Fonts/simhei.ttf'))
        except:
            pass  # 如果字体注册失败，使用默认字体
        
        # 标准化路径分隔符
        normalized_path = file_path.replace('/', '\\')
        
        # 分离文件夹路径和文件名
        if '\\' in normalized_path:
            folder_path = normalized_path.rsplit('\\', 1)[0]
            file_name = normalized_path.rsplit('\\', 1)[1]
        else:
            folder_path = ''
            file_name = normalized_path
        
        # 查询审批记录
        rows = query('''
            SELECT fa.id, fa.file_name, fa.status,
                   fa.check_admin_name, fa.check_admin_approved_at, fa.check_admin_comment,
                   fa.target_mine_admin_id, fa.target_mine_admin_name,
                   fa.final_approver_name, fa.final_approved_at, fa.final_approver_comment,
                   u1.signature as check_admin_signature,
                   u2.signature as mine_admin_signature,
                   fa.target_path
            FROM file_approvals fa
            LEFT JOIN users u1 ON fa.check_admin_name = u1.username
            LEFT JOIN users u2 ON fa.final_approver_name = u2.username
            WHERE fa.target_path = %s AND fa.file_name = %s AND fa.status = 'approved'
            ORDER BY fa.final_approved_at DESC
            LIMIT 1
        ''', (folder_path, file_name))
        
        if not rows:
            return jsonify({'success': False, 'error': '未找到审批记录'}), 404
        
        row = rows[0]
        
        # 创建PDF
        pdf_filename = f"审批信息_{sanitize_name(file_name)}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        pdf_path = os.path.join(TMP_UPLOAD_FOLDER, pdf_filename)
        
        # 确保临时目录存在
        os.makedirs(TMP_UPLOAD_FOLDER, exist_ok=True)
        
        # 创建文档，设置边距
        doc = SimpleDocTemplate(
            pdf_path, 
            pagesize=A4,
            leftMargin=2*cm,
            rightMargin=2*cm,
            topMargin=2*cm,
            bottomMargin=2*cm
        )
        story = []
        
        # 定义样式
        styles = getSampleStyleSheet()
        
        # 标题样式
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontName='SimHei',
            fontSize=20,
            textColor=colors.HexColor('#1e293b'),
            spaceAfter=24,
            alignment=TA_CENTER,
            leading=28
        )
        
        # 二级标题样式
        heading_style = ParagraphStyle(
            'CustomHeading',
            parent=styles['Heading2'],
            fontName='SimHei',
            fontSize=14,
            textColor=colors.HexColor('#3b82f6'),
            spaceAfter=12,
            spaceBefore=12,
            leading=20
        )
        
        # 正文样式
        normal_style = ParagraphStyle(
            'CustomNormal',
            parent=styles['Normal'],
            fontName='SimSun',
            fontSize=11,
            textColor=colors.HexColor('#374151'),
            leading=16,
            wordWrap='CJK'
        )
        
        # 表格标签样式（加粗）
        label_style = ParagraphStyle(
            'LabelStyle',
            parent=styles['Normal'],
            fontName='SimHei',
            fontSize=11,
            textColor=colors.HexColor('#1f2937'),
            leading=16,
            wordWrap='CJK'
        )
        
        # 表格内容样式（自动换行）
        content_style = ParagraphStyle(
            'ContentStyle',
            parent=styles['Normal'],
            fontName='SimSun',
            fontSize=10,
            textColor=colors.HexColor('#475569'),
            leading=15,
            wordWrap='CJK',
            alignment=TA_LEFT
        )
        
        # 标题
        story.append(Paragraph('文件审批信息', title_style))
        story.append(Spacer(1, 0.5*cm))
        
        # 文件信息部分
        story.append(Paragraph('📄 文件信息', heading_style))
        
        # 使用 Paragraph 包装表格内容，确保自动换行
        file_info_data = [
            [Paragraph('<b>文件名</b>', label_style), Paragraph(file_name, content_style)],
            [Paragraph('<b>文件路径</b>', label_style), Paragraph(row[13] or '-', content_style)],
            [Paragraph('<b>审批状态</b>', label_style), Paragraph('<font color="#10b981">✓ 已审批通过</font>', content_style)]
        ]
        
        # 计算可用宽度
        available_width = A4[0] - 4*cm  # 总宽度减去左右边距
        label_width = 3.5*cm
        content_width = available_width - label_width
        
        file_info_table = Table(file_info_data, colWidths=[label_width, content_width])
        file_info_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#f8fafc')),
            ('TEXTCOLOR', (0, 0), (-1, -1), colors.HexColor('#374151')),
            ('ALIGN', (0, 0), (0, -1), 'LEFT'),
            ('ALIGN', (1, 0), (1, -1), 'LEFT'),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#e2e8f0')),
            ('LEFTPADDING', (0, 0), (-1, -1), 12),
            ('RIGHTPADDING', (0, 0), (-1, -1), 12),
            ('TOPPADDING', (0, 0), (-1, -1), 10),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
            ('ROWBACKGROUNDS', (0, 0), (-1, -1), [colors.white, colors.HexColor('#f9fafb')]),
        ]))
        story.append(file_info_table)
        story.append(Spacer(1, 0.6*cm))
        
        # 审批记录部分
        story.append(Paragraph('✓ 审批记录', heading_style))
        story.append(Spacer(1, 0.3*cm))
        
        # 第一阶段审批人（检查管理员）
        if row[3]:
            story.append(Paragraph('<font color="#3b82f6"><b>【检查管理员审批】</b></font>', normal_style))
            story.append(Spacer(1, 0.3*cm))
            
            approver1_data = [
                [Paragraph('<b>审批人</b>', label_style), Paragraph(row[3], content_style)],
                [Paragraph('<b>审批时间</b>', label_style), Paragraph(str(row[4]) if row[4] else '-', content_style)],
                [Paragraph('<b>审批意见</b>', label_style), Paragraph(row[5] if row[5] else '无', content_style)]
            ]
            
            approver1_table = Table(approver1_data, colWidths=[label_width, content_width])
            approver1_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#eff6ff')),
                ('TEXTCOLOR', (0, 0), (-1, -1), colors.HexColor('#374151')),
                ('ALIGN', (0, 0), (0, -1), 'LEFT'),
                ('ALIGN', (1, 0), (1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#bfdbfe')),
                ('LEFTPADDING', (0, 0), (-1, -1), 12),
                ('RIGHTPADDING', (0, 0), (-1, -1), 12),
                ('TOPPADDING', (0, 0), (-1, -1), 10),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
            ]))
            story.append(approver1_table)
            
            # 添加签名图片
            if row[11]:
                sig_path = os.path.join(SIGNATURE_DIR, row[11])
                if os.path.exists(sig_path):
                    story.append(Spacer(1, 0.3*cm))
                    story.append(Paragraph('<b>电子签名：</b>', normal_style))
                    story.append(Spacer(1, 0.2*cm))
                    try:
                        sig_img = Image(sig_path, width=4*cm, height=1.5*cm)
                        story.append(sig_img)
                    except:
                        story.append(Paragraph('<i>签名图片加载失败</i>', content_style))
            
            story.append(Spacer(1, 0.6*cm))
        
        # 第二阶段审批人（矿区管理员）- 仅当 target_mine_admin_id 不为空时才添加
        if row[6] and row[8]:  # target_mine_admin_id 和 final_approver_name 都存在
            story.append(Paragraph('<font color="#10b981"><b>【矿区管理员审批】</b></font>', normal_style))
            story.append(Spacer(1, 0.3*cm))
            
            approver2_data = [
                [Paragraph('<b>审批人</b>', label_style), Paragraph(row[8], content_style)],
                [Paragraph('<b>审批时间</b>', label_style), Paragraph(str(row[9]) if row[9] else '-', content_style)],
                [Paragraph('<b>审批意见</b>', label_style), Paragraph(row[10] if row[10] else '无', content_style)]
            ]
            
            approver2_table = Table(approver2_data, colWidths=[label_width, content_width])
            approver2_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#f0fdf4')),
                ('TEXTCOLOR', (0, 0), (-1, -1), colors.HexColor('#374151')),
                ('ALIGN', (0, 0), (0, -1), 'LEFT'),
                ('ALIGN', (1, 0), (1, -1), 'LEFT'),
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#bbf7d0')),
                ('LEFTPADDING', (0, 0), (-1, -1), 12),
                ('RIGHTPADDING', (0, 0), (-1, -1), 12),
                ('TOPPADDING', (0, 0), (-1, -1), 10),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 10),
            ]))
            story.append(approver2_table)
            
            # 添加签名图片
            if row[12]:
                sig_path = os.path.join(SIGNATURE_DIR, row[12])
                if os.path.exists(sig_path):
                    story.append(Spacer(1, 0.3*cm))
                    story.append(Paragraph('<b>电子签名：</b>', normal_style))
                    story.append(Spacer(1, 0.2*cm))
                    try:
                        sig_img = Image(sig_path, width=4*cm, height=1.5*cm)
                        story.append(sig_img)
                    except:
                        story.append(Paragraph('<i>签名图片加载失败</i>', content_style))
            
            story.append(Spacer(1, 0.6*cm))
        
        # 添加页脚信息
        story.append(Spacer(1, 1*cm))
        footer_style = ParagraphStyle(
            'Footer',
            parent=styles['Normal'],
            fontName='SimSun',
            fontSize=9,
            textColor=colors.HexColor('#94a3b8'),
            alignment=TA_CENTER
        )
        story.append(Paragraph(f'导出时间：{datetime.now().strftime("%Y年%m月%d日 %H:%M:%S")}', footer_style))
        
        # 生成PDF
        doc.build(story)
        
        # 返回PDF文件
        return send_file(pdf_path, as_attachment=True, download_name=pdf_filename, mimetype='application/pdf')
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
