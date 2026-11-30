from django.urls import path
from . import views

app_name = 'expenses'
urlpatterns = [
    path('', views.expense_list, name='list'),
    path('new/', views.expense_create, name='create'),
    path('vendors/', views.vendor_report, name='vendor_report'),
    path('employee-payable/', views.employee_payable, name='employee_payable'),
    path('salary/', views.salary_report, name='salary'),
    path('credit/<int:pk>/settle/', views.credit_settle, name='credit_settle'),
    path('<int:pk>/approve/', views.approve_expense, name='approve'),
    path('categories/', views.category_list, name='category_list'),
    path('categories/new/', views.category_create, name='category_create'),
    path('categories/<int:pk>/edit/', views.category_edit, name='category_edit'),
    path('categories/<int:pk>/delete/', views.category_delete, name='category_delete'),
]
