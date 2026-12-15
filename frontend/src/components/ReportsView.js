import React, { useState, useEffect } from 'react';
import axios from 'axios';
import { Bar, BarChart, CartesianGrid, Cell, Legend, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { apiService, useAppContext } from '../context/AppContext.js'; // CHANGED: Import context


// Create axios instance with JWT token
const API_BASE_URL = process.env.REACT_APP_API_URL ?? (process.env.NODE_ENV === 'production' ? '' : 'http://localhost:5000');
const api = axios.create({
    baseURL: `${API_BASE_URL}/api`,
});
api.interceptors.request.use((config) => {
    const token = localStorage.getItem('token');
    if (token) {
        config.headers.Authorization = `Bearer ${token}`;
    }
    return config;
});

const ReportsView = () => {
    const [monthlyRevenue, setMonthlyRevenue] = useState([]);
    const [totalSales, setTotalSales] = useState([]);
    const [unpaidPayments, setUnpaidPayments] = useState([]);
    const [customerNumbers, setCustomerNumbers] = useState([]);
    const [expensesTotal, setExpensesTotal] = useState([]);
    const [activeSubscriptionsByPlan, setActiveSubscriptionsByPlan] = useState([]);

    useEffect(() => {
        apiService.fetchMonthlyRevenue().then(res => setMonthlyRevenue(res.data)).catch(console.error);
       // api.get('/reports/total-sales').then(res => setTotalSales(res.data)).catch(console.error);
        apiService.fetchTotalSales().then(res => setTotalSales(res.data)).catch(console.error);
        apiService.fetchUnpaidPayments().then(res => setUnpaidPayments(res.data)).catch(console.error);
        apiService.fetchCustomerNumbers().then(res => setCustomerNumbers(res.data)).catch(console.error);
        apiService.fetchExpensesTotal().then(res => setExpensesTotal(res.data)).catch(console.error);
        apiService.fetchActiveSubscriptionsByPlan().then(res => setActiveSubscriptionsByPlan(res.data)).catch(console.error);
    }, []);

    // Create pie chart data for subscription plans
    const createSubscriptionPlanChartData = (data) => {
        const colors = [
            'rgba(255, 99, 132, 0.6)',
            'rgba(54, 162, 235, 0.6)',
            'rgba(255, 205, 86, 0.6)',
            'rgba(75, 192, 192, 0.6)',
            'rgba(153, 102, 255, 0.6)',
            'rgba(255, 159, 64, 0.6)',
            'rgba(199, 199, 199, 0.6)',
            'rgba(83, 102, 255, 0.6)',
        ];

        return data.map((item, index) => ({
            name: item.plan_name,
            value: item.active_count,
            color: colors[index % colors.length],
        }));
    };

    const subscriptionPlanData = createSubscriptionPlanChartData(activeSubscriptionsByPlan);
    const subscriptionTotal = activeSubscriptionsByPlan.reduce((total, item) => total + item.active_count, 0);

    return (
        <div style={{ padding: '20px' }}>
            <h2 style={{ textAlign: 'center', marginBottom: '20px' }}>Monthly Reports</h2>
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '20px', marginBottom: '20px' }}>
                <ChartBox title="Net Revenue Received" data={monthlyRevenue} label="Net Revenue" color="rgba(75,192,192,0.4)" />
                <ChartBox title="Total Sales (Paid)" data={totalSales} label="Total Sales" color="rgba(255,99,132,0.4)" />
                <ChartBox title="Total Unpaid Payments" data={unpaidPayments} label="Unpaid Payments" color="rgba(255,159,64,0.4)" />
                <ChartBox title="Customer Numbers" data={customerNumbers} label="Customers" color="rgba(54,162,235,0.4)" />
                <ChartBox title="Expenses Total" data={expensesTotal} label="Expenses" color="rgba(153,102,255,0.4)" />

                {/* New subscription plans chart */}
                <div style={chartContainerStyle}>
                    <h3>Active Subscriptions by Plan</h3>
                    {activeSubscriptionsByPlan.length > 0 ? (
                        <>
                            <div style={{ textAlign: 'center', fontWeight: 'bold' }}>Distribution of Active Subscriptions</div>
                            <ResponsiveContainer width="100%" height={300}>
                                <PieChart>
                                    <Pie data={subscriptionPlanData} dataKey="value" nameKey="name" startAngle={90} endAngle={-270} isAnimationActive={false} strokeWidth={2}>
                                        {subscriptionPlanData.map((item, index) => (
                                            <Cell key={index} fill={item.color} stroke={item.color.replace('0.6', '1')} />
                                        ))}
                                    </Pie>
                                    <Legend layout="vertical" align="right" verticalAlign="middle" iconType="circle" />
                                    <Tooltip formatter={(value, name) => [`${value} (${((value / subscriptionTotal) * 100).toFixed(1)}%)`, name]} />
                                </PieChart>
                            </ResponsiveContainer>
                        </>
                    ) : (
                        <div style={{ textAlign: 'center', padding: '40px', color: '#666' }}>
                            No active subscriptions found
                        </div>
                    )}
                </div>
            </div>
        </div>
    );
};

const ChartBox = ({ title, data, label, color }) => (
    <div style={chartContainerStyle}>
        <h3>{title}</h3>
        <ResponsiveContainer width="100%" height={300}>
            <BarChart data={data}>
                <CartesianGrid strokeDasharray="3 3" />
                <XAxis dataKey="month" />
                <YAxis domain={[min => Math.min(0, min), max => Math.max(0, max)]} />
                <Tooltip />
                <Legend verticalAlign="top" />
                <Bar dataKey="value" name={label} fill={color} stroke={color} strokeWidth={1} isAnimationActive={false} />
            </BarChart>
        </ResponsiveContainer>
    </div>
);

const chartContainerStyle = {
    minWidth: 0,
    backgroundColor: '#ffffff',
    padding: '20px',
    borderRadius: '8px',
    boxShadow: '0 2px 4px rgba(0, 0, 0, 0.1)',
};


export default ReportsView;