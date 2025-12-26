"""
权限管理服务
统一管理系统中的角色权限检查
"""

from sys.db import query

# 角色常量（从数据库加载）
ROLES = {}
ROLE_IDS = {}

# 权限管理器（懒加载）
_permission_manager = None


def get_permission_manager():
    """获取权限管理器实例（懒加载）"""
    global _permission_manager
    if _permission_manager is None:
        try:
            from sys.services.permission_db import get_permission_manager as get_db_manager
            _permission_manager = get_db_manager()
        except Exception as e:
            print(f"[WARNING] 无法加载数据库权限管理器: {e}")
    return _permission_manager


def init_roles():
    """从数据库加载角色定义"""
    global ROLES, ROLE_IDS
    try:
        rows = query("SELECT id, name, description FROM roles")
        ROLES = {}
        ROLE_IDS = {}
        for row in rows:
            role_id, name, desc = row[0], row[1], row[2]
            ROLES[name] = {'id': role_id, 'name': name, 'description': desc}
            ROLE_IDS[role_id] = name
    except Exception as e:
        print(f"[WARNING] Failed to load roles from database: {e}")
        # 回退到默认角色
        ROLES = {
            'admin': {'id': 1, 'name': 'admin', 'description': '系统管理员'},
            'mine_admin': {'id': 2, 'name': 'mine_admin', 'description': '矿区管理员'},
            'check_admin': {'id': 3, 'name': 'check_admin', 'description': '检查管理员'},
            'uploader': {'id': 4, 'name': 'uploader', 'description': '普通上传员'}
        }
        ROLE_IDS = {1: 'admin', 2: 'mine_admin', 3: 'check_admin', 4: 'uploader'}


def get_role_name(role_id):
    """根据角色ID获取角色名称"""
    if not ROLE_IDS:
        init_roles()
    return ROLE_IDS.get(role_id)


def get_role_id(role_name):
    """根据角色名称获取角色ID"""
    if not ROLES:
        init_roles()
    role_info = ROLES.get(role_name)
    return role_info['id'] if role_info else None


class Permission:
    """权限检查类"""
    
    # 角色层级（数字越大权限越高）
    ROLE_HIERARCHY = {
        'uploader': 1,
        'check_admin': 2,
        'mine_admin': 3,
        'admin': 4
    }
    
    def __init__(self, user):
        """
        初始化权限检查器
        
        Args:
            user: 用户信息字典，包含 role, id, mines, checks, permissions 等字段
        """
        self.user = user or {}
        self.role = self.user.get('role', '')
        self.user_id = self.user.get('id')
        self.username = self.user.get('username', '')
        self.mines = self.user.get('mines', [])
        self.checks = self.user.get('checks', [])
        self.permissions = set(self.user.get('permissions', []))  # 用户的操作权限集合
    
    def is_admin(self):
        """是否是系统管理员"""
        return self.role == 'admin'
    
    def is_mine_admin(self):
        """是否是矿区管理员"""
        return self.role == 'mine_admin'
    
    def is_check_admin(self):
        """是否是检查管理员"""
        return self.role == 'check_admin'
    
    def is_uploader(self):
        """是否是普通上传员"""
        return self.role == 'uploader'
    
    def has_permission(self, permission_name):
        """
        检查用户是否拥有指定的操作权限
        
        Args:
            permission_name: 权限名称，如 'view_all_files', 'delete_file' 等
            
        Returns:
            bool: 是否拥有该权限
        """
        return permission_name in self.permissions
    
    def has_any_permission(self, *permission_names):
        """
        检查用户是否拥有任意一个指定权限
        
        Args:
            *permission_names: 权限名称列表
            
        Returns:
            bool: 是否拥有任意一个权限
        """
        return any(perm in self.permissions for perm in permission_names)
    
    def has_all_permissions(self, *permission_names):
        """
        检查用户是否拥有所有指定权限
        
        Args:
            *permission_names: 权限名称列表
            
        Returns:
            bool: 是否拥有所有权限
        """
        return all(perm in self.permissions for perm in permission_names)
    
    def has_role(self, *roles):
        """
        检查用户是否拥有指定角色之一
        
        Args:
            *roles: 角色名称列表
            
        Returns:
            bool: 是否拥有其中任一角色
        """
        return self.role in roles
    
    def has_permission(self, permission_name):
        """
        检查用户是否拥有指定权限（从数据库加载）
        
        Args:
            permission_name: 权限名称（如 'view_all_files', 'upload_file'）
            
        Returns:
            bool: 是否拥有该权限
        """
        manager = get_permission_manager()
        if manager:
            return manager.has_permission(self.role, permission_name)
        
        # 回退到默认权限检查
        default_permissions = {
            'admin': {'view_all_files', 'upload_file', 'delete_file', 'manage_all_users'},
            'mine_admin': {'view_mine_files', 'upload_file', 'delete_file', 'manage_mine_users'},
            'check_admin': {'view_check_files', 'upload_file', 'delete_file'},
            'uploader': {'view_own_files', 'download_file'}
        }
        return permission_name in default_permissions.get(self.role, set())
    
    def get_permissions(self):
        """
        获取用户的所有权限列表
        
        Returns:
            set: 权限名称集合
        """
        manager = get_permission_manager()
        if manager:
            return manager.get_role_permissions(self.role)
        return set()
    
    def role_level(self):
        """获取当前用户的角色层级"""
        return self.ROLE_HIERARCHY.get(self.role, 0)
    
    def has_higher_role_than(self, role_name):
        """
        检查当前用户的角色是否高于指定角色
        
        Args:
            role_name: 要比较的角色名称
            
        Returns:
            bool: 是否角色更高
        """
        return self.role_level() > self.ROLE_HIERARCHY.get(role_name, 0)
    
    def can_view_all_files(self):
        """是否可以查看所有文件"""
        return self.is_admin()
    
    def can_view_mine_files(self, mine):
        """
        是否可以查看指定矿区的文件
        
        Args:
            mine: 矿区名称
            
        Returns:
            bool: 是否有权限
        """
        if self.is_admin():
            return True
        if self.is_mine_admin():
            return mine in self.mines
        if self.is_check_admin():
            # 检查是否有该矿区的任何检查项目权限
            return any(c.get('mine') == mine for c in self.checks)
        return False
    
    def can_view_check_files(self, mine, category, title=None):
        """
        是否可以查看指定检查项目的文件
        
        Args:
            mine: 矿区名称
            category: 检查类别（第二层，如"机电运输检查"）
            title: 检查名称（第三层，如"常态化运行考核检查"），可选
            
        Returns:
            bool: 是否有权限
        """
        if self.is_admin():
            return True
        if self.is_mine_admin():
            return mine in self.mines
        if self.is_check_admin():
            # 修复：正确匹配 category 和 check（title）
            return any(
                c.get('mine') == mine and 
                c.get('category') == category and
                (not title or c.get('check') == title)  # 如果指定了 title，也要匹配
                for c in self.checks
            )
        return False
    
    def can_view_file(self, file_info):
        """
        是否可以查看指定文件
        
        Args:
            file_info: 文件信息，包含 uploader_id, mine, category, title 等
            
        Returns:
            bool: 是否有权限
        """
        if self.is_admin():
            return True
        
        # 获取文件所属的矿区、类别和检查名称
        mine = file_info.get('mine')
        category = file_info.get('category')
        title = file_info.get('title')  # 检查名称（第三层）
        uploader_id = file_info.get('uploader_id')
        
        if self.is_uploader():
            # 上传员只能看自己上传的
            return uploader_id == self.user_id
        
        if self.is_mine_admin():
            # 矿区管理员可以看所属矿区的
            return mine in self.mines
        
        if self.is_check_admin():
            # 检查管理员可以看分配的检查项目的
            # 修复：传入 title（检查名称）而不是 category
            return self.can_view_check_files(mine, category, title)
        
        return False
    
    def can_upload(self, mine=None, category=None, title=None):
        """
        是否可以上传文件
        
        Args:
            mine: 目标矿区
            category: 目标检查类别
            title: 目标检查名称（可选）
            
        Returns:
            bool: 是否有权限
        """
        if self.is_admin():
            return True
        
        if self.is_uploader():
            # 上传员可以上传，但只能看到自己的
            return True
        
        if mine and self.is_mine_admin():
            return mine in self.mines
        
        if mine and category and self.is_check_admin():
            return self.can_view_check_files(mine, category, title)
        
        return False
    
    def can_delete(self, file_info):
        """
        是否可以删除文件
        
        Args:
            file_info: 文件信息
            
        Returns:
            bool: 是否有权限
        """
        # 删除权限与查看权限相同
        return self.can_view_file(file_info)
    
    def can_manage_users(self):
        """是否可以管理用户"""
        return self.is_admin() or self.is_mine_admin()
    
    def can_restore_trash(self):
        """是否可以恢复回收站文件"""
        return not self.is_uploader()
    
    def get_file_query_conditions(self, file_alias: str = 'f', folder_alias: str = 'fold', file_uploader_field: str | None = None):
        """
        获取文件查询的SQL条件和参数
        用于在SQL查询中过滤用户有权限查看的文件
        
        Returns:
            tuple: (where_clauses, params)
                where_clauses: SQL WHERE 条件列表
                params: 对应的参数列表
        """
        where = []
        params = []
        if not file_uploader_field:
            file_uploader_field = f"{file_alias}.uploader_id"
        
        if self.is_admin():
            # 管理员无限制
            return where, params
        
        if self.is_uploader():
            # 上传员只看自己的
            where.append(f"{file_uploader_field} = %s")
            params.append(self.user_id)
        elif self.is_mine_admin():
            # 矿区管理员看所属矿区的
            if self.mines:
                placeholders = ",".join(["%s"] * len(self.mines))
                where.append(f"{folder_alias}.mine IN ({placeholders})")
                params.extend(self.mines)
            else:
                where.append("0")  # 无权限
        elif self.is_check_admin():
            # 检查管理员看分配的检查项目的（包括子目录）
            # 修复：使用 path LIKE 匹配，而不是精确匹配 title
            # 这样可以匹配到检查项目下所有子目录中的文件
            if self.checks:
                check_conditions = []
                for c in self.checks:
                    mine = c.get('mine', '')
                    category = c.get('category', '')
                    check_name = c.get('check', '')
                    # 使用 path LIKE 匹配：路径包含 矿区/类别/检查项目/ 的文件
                    # 同时也匹配直接在检查项目目录下的文件
                    check_conditions.append(
                        f"(REPLACE({folder_alias}.path, '\\\\', '/') LIKE %s)"
                    )
                    # 构建路径模式：%/矿区/类别/检查项目% 或 %\矿区\类别\检查项目%
                    path_pattern = f"%/{mine}/{category}/{check_name}%"
                    params.append(path_pattern)
                where.append("(" + " OR ".join(check_conditions) + ")")
            else:
                where.append("0")  # 无权限
        
        return where, params


# 初始化角色数据
init_roles()
