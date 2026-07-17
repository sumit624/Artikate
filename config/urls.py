from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('silk/', include('silk.urls', namespace='silk')),
    path('api/orders/', include('apps.orders.urls')),
    path('api/', include('apps.tenancy.urls')),
]
