from django.contrib import admin
from .models import (
    EmployeeBranchPayTerms, EmployeeCompensation,
    EmployeeServiceCommissionRate, Expense, ExpenseCategory,
    ExpenseApprovalSettings,
)


@admin.register(ExpenseCategory)
class ExpenseCategoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'approval_required', 'is_active']
    list_filter = ['is_active', 'approval_required']
    search_fields = ['name', 'description']


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = [
        'expense_date', 'category', 'employee', 'compensation_type',
        'description', 'amount', 'status', 'paid_by', 'approved_by',
    ]
    list_filter = ['status', 'category', 'expense_date', 'payment_method']
    search_fields = ['description', 'reference', 'paid_by__username']
    readonly_fields = ['created_at', 'created_by']
    fieldsets = (
        ('Basic Info', {
            'fields': (
                'expense_date', 'category', 'employee', 'compensation_type',
                'description', 'amount', 'payment_method',
            )
        }),
        ('Attachments & Billability', {
            'fields': ('receipt_upload', 'is_billable', 'reference')
        }),
        ('Related Records', {
            'fields': ('client', 'job_card')
        }),
        ('People', {
            'fields': ('paid_by', 'approved_by')
        }),
        ('Status & Audit', {
            'fields': ('status', 'is_reimbursed', 'created_by', 'created_at')
        }),
    )


@admin.register(EmployeeCompensation)
class EmployeeCompensationAdmin(admin.ModelAdmin):
    list_display = ['employee', 'salary_amount', 'allowance_amount', 'updated_at']
    search_fields = ['employee__username', 'employee__first_name', 'employee__last_name']
    readonly_fields = ['updated_at']


@admin.register(EmployeeBranchPayTerms)
class EmployeeBranchPayTermsAdmin(admin.ModelAdmin):
    list_display = [
        'employee', 'branch', 'salary_mode', 'salary_amount',
        'salary_percentage', 'allowance_amount', 'updated_at',
    ]
    list_filter = ['branch', 'salary_mode']
    search_fields = [
        'employee__username', 'employee__first_name', 'employee__last_name',
        'branch__name',
    ]
    readonly_fields = ['updated_at']


@admin.register(EmployeeServiceCommissionRate)
class EmployeeServiceCommissionRateAdmin(admin.ModelAdmin):
    list_display = [
        'employee', 'branch', 'service_type', 'rate_mode', 'rate',
        'is_active', 'updated_at',
    ]
    list_filter = ['branch', 'rate_mode', 'is_active']
    search_fields = [
        'employee__username', 'employee__first_name', 'employee__last_name',
        'branch__name', 'service_type__name',
    ]
    readonly_fields = ['updated_at']


@admin.register(ExpenseApprovalSettings)
class ExpenseApprovalSettingsAdmin(admin.ModelAdmin):
    list_display = ['auto_approve_under_amount', 'require_receipt_under_amount']
    fieldsets = (
        ('Auto-Approve Rules', {
            'fields': ('auto_approve_under_amount', 'auto_approve_expense_categories'),
            'description': 'Set amount thresholds and categories for auto-approval'
        }),
        ('Receipt Requirements', {
            'fields': ('require_receipt_under_amount',),
            'description': 'Require receipt upload for expenses above this amount'
        }),
    )
    
    def has_add_permission(self, request):
        # Limit to one settings record
        return not ExpenseApprovalSettings.objects.exists()
    
    def has_delete_permission(self, request, obj=None):
        # Never allow deletion
        return False
