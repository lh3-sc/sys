"""
数据库权限服务扩展
从数据库动态加载权限配置
"""

from sys.db import query

class PermissionManager:
    """权限管理器 - 从数据库加载权限"""
    
    _instance = None
    _permissions = {}
    _role_permissions = {}
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._load_permissions()
        return cls._instance
    
    def _load_permissions(self):
        """从数据库加载所有权限配置"""
        try:
            # 加载所有权限
            rows = query("""
                SELECT id, name, display_name, description, category 
                FROM permissions
            """)
            
            self._permissions = {}
            for row in rows:
                perm_id, name, display_name, desc, category = row
                self._permissions[name] = {
                    'id': perm_id,
                    'name': name,
                    'display_name': display_name,
                    'description': desc,
                    'category': category
                }
            
            # 加载角色权限映射
            rows = query("""
                SELECT r.name, p.name
                FROM role_permissions rp
                JOIN roles r ON rp.role_id = r.id
                JOIN permissions p ON rp.permission_id = p.id
                WHERE rp.granted = 1
            """)
            
            self._role_permissions = {}
            for row in rows:
                role_name, perm_name = row
                if role_name not in self._role_permissions:
                    self._role_permissions[role_name] = set()
                self._role_permissions[role_name].add(perm_name)
            
            print(f"[INFO] 加载了 {len(self._permissions)} 个权限定义")
            print(f"[INFO] 加载了 {len(self._role_permissions)} 个角色的权限配置")
            
        except Exception as e:
            print(f"[WARNING] 无法从数据库加载权限: {e}")
            # 使用默认权限配置
            self._init_default_permissions()
    
    def _init_default_permissions(self):
        """初始化默认权限（当数据库不可用时）"""
        self._role_permissions = {
            'admin': {
                'view_all_files', 'upload_file', 'delete_file', 'download_file',
                'restore_trash', 'manage_all_users', 'view_audit_log', 'system_config',
                'manage_roles', 'view_statistics', 'upload_checklist', 'manage_checklist'
            },
            'mine_admin': {
                'view_mine_files', 'upload_file', 'delete_file', 'download_file',
                'restore_trash', 'manage_mine_users', 'view_users', 'create_user',
                'edit_user', 'view_statistics', 'upload_checklist', 'view_checklist'
            },
            'check_admin': {
                'view_check_files', 'upload_file', 'delete_file', 'download_file',
                'restore_trash', 'view_checklist', 'upload_checklist'
            },
            'uploader': {
                'view_own_files', 'download_file'
            }
        }
    
    def reload(self):
        """重新加载权限配置"""
        self._load_permissions()
    
    def has_permission(self, role_name, permission_name):
        """
        检查角色是否拥有指定权限
        
        Args:
            role_name: 角色名称
            permission_name: 权限名称
            
        Returns:
            bool: 是否拥有权限
        """
        if role_name not in self._role_permissions:
            return False
        return permission_name in self._role_permissions[role_name]
    
    def get_role_permissions(self, role_name):
        """
        获取角色的所有权限
        
        Args:
            role_name: 角色名称
            
        Returns:
            set: 权限名称集合
        """
        return self._role_permissions.get(role_name, set())
    
    def get_permission_info(self, permission_name):
        """
        获取权限信息
        
        Args:
            permission_name: 权限名称
            
        Returns:
            dict: 权限信息
        """
        return self._permissions.get(permission_name)
    
    def get_all_permissions(self):
        """获取所有权限"""
        return self._permissions.copy()


# 全局权限管理器实例
_permission_manager = None

def get_permission_manager():
    """获取权限管理器实例"""
    global _permission_manager
    if _permission_manager is None:
        _permission_manager = PermissionManager()
    return _permission_manager


def check_db_permission(user_id, permission_name):
    """
    直接从数据库检查用户权限（适用于关键操作）
    
    Args:
        user_id: 用户ID
        permission_name: 权限名称
        
    Returns:
        bool: 是否有权限
    """
    try:
        result = query("""
            SELECT has_permission(%s, %s)
        """, (user_id, permission_name))
        return bool(result[0][0]) if result else False
    except Exception as e:
        print(f"[ERROR] 检查权限失败: {e}")
        return False
