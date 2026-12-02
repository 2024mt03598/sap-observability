#Simulation  Infra Alert :

1 > Simulate  FS alert for  Root FS /  FS going Beyond 85 % 

sudo su -  

cd /media/temp  

fallocate -l 5G  temp_5gb.img 

  

2 > Simulate  FS alert for  oraarch FS going Beyond 85 % 

sudo su -  

cd /oracle/SRE/oraarch/  

fallocate -l 3.5G  temp_3gb.img 

  

3 > Simulate CPU usage alert :  

sudo su -  

cd /tmp 

./cpu_load.sh 600   & 

  

3 > Simulate Memory usage alert :  

sudo su -  

cd /tmp 

./mem_load.sh 600  & 

#Simulation  Services  Alert

  > Stop the Database 

Login in with user orasre on r3server & execute commands below on sql prompt 
  #r3server > sudo su - orasre 
  #r3server > sqlplus / as sysdba 
  #shutdown immediate 

  > Stop the Database 
  #r3server > sudo su - sreadm
  #r3server > stopsap

  
  
  
 
  
