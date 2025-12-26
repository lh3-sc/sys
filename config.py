import os

# Database URI (SQLAlchemy style, but we use PyMySQL connector directly)
MDOCS_DB_URI = os.environ.get('MDOCS_DB_URI', 'mysql+pymysql://root:csl20001031.%21%3F@localhost/mine_docs')

# Filesystem roots
BASE_CHECK_PATH = os.environ.get('BASE_CHECK_PATH', r'D:\HX\Multidata_files\check')
# Checklist root for structure creation
CHECKLIST_ROOT = os.environ.get('CHECKLIST_ROOT', r'D:\HX\Multidata_files\check')
TMP_UPLOAD_FOLDER = os.environ.get('TMP_UPLOAD_FOLDER', r'D:\HX\Multidata_files\temp_folder')
VERSIONS_ROOT = os.environ.get('VERSIONS_ROOT', r'D:\HX\Multidata_files\check\_versions')
# Recycle bin root
TRASH_ROOT = os.environ.get('TRASH_ROOT', r'D:\HX\Multidata_files\trash')
# Signature storage directory
SIGNATURE_DIR = os.environ.get('SIGNATURE_DIR', r'D:\HX\Multidata_files\signature')
# Cabinet storage directory (电子信息柜)
CABINET_ROOT = os.environ.get('CABINET_ROOT', r'D:\HX\Multidata_files\cabinet')
# AI reference documents storage directory (AI问答参考文档)
AI_REFERENCE_ROOT = os.environ.get('AI_REFERENCE_ROOT', r'D:\HX\Multidata_files\ai_reference')

# Upload constraints
ALLOWED_CHECKLIST_EXTENSIONS = {'xls', 'xlsx', 'doc', 'docx', 'pdf'}
ALLOWED_ARCHIVE_EXTENSIONS = {'docx', 'doc', 'pdf', 'txt', 'jpg', 'png', 'jpeg', 'xls', 'xlsx', 'dwg', 'dxf'}

# Roles
ROLES = ['admin', 'mine_admin', 'check_admin', 'uploader']
